// SPDX-License-Identifier: AGPL-3.0-only
//! Structure changes through the API (stage plan 8a.1): saved subsets.
//!
//! As in niisa_ref/api.py: save_subset creates, replaces or deletes a subset in a sandbox; a
//! sandbox sees the base's subsets as they were when it branched plus its own operations;
//! commit applies them to the base (meta) as one version with the cells; revert puts back the
//! definitions a version changed. Definitions are checked by the compiler (compile.rs
//! define_subset) against the model document the engine directory keeps (source.json), so the
//! errors are the reference's word for word.

use std::collections::{HashMap, HashSet};
use crate::api::{api_err, as_str, model_err, truthy, Api, ApiError, Res};
use crate::key::Key;
use crate::meta::{closest, normalise};
use crate::subsets::SubsetDef;
use serde_json::{json, Map, Value};

pub(crate) fn structure_err(problem: impl Into<String>, options: Vec<String>, suggestion: impl Into<String>) -> ApiError {
    ApiError { kind: "StructureError", problem: problem.into(), options, suggestion: Some(suggestion.into()) }
}

fn from_compile(e: crate::compile::CompileError) -> ApiError {
    ApiError { kind: e.kind, problem: e.problem, options: e.options, suggestion: e.suggestion }
}

/// A subset from its resolved definition, with its text patterns compiled.
pub(crate) fn def_from_json(v: Value) -> SubsetDef {
    let mut def: SubsetDef = serde_json::from_value(v).expect("a resolved subset");
    if let Some(t) = def.text.as_mut() {
        t.compiled = t.patterns.iter().map(|p| crate::subsets::compile(p).expect("checked when defined")).collect();
    }
    def
}

/// An operation without its "was" (as create and refresh replay it).
pub(crate) fn without_was(op: &Value) -> Value {
    let mut m = op.as_object().cloned().unwrap_or_default();
    m.remove("was");
    Value::Object(m)
}

impl<K: Key> Api<K> {
    /// Each dimension's subsets as the base (None) or a sandbox (its overlay) sees them.
    pub(crate) fn subset_pool(&self, overlay: Option<u32>, di: usize) -> &[SubsetDef] {
        match overlay.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o)) {
            Some(sb) if !sb.subsets.is_empty() => &sb.subsets[di],
            _ => &self.meta.dimensions[di].subsets,
        }
    }

    pub(crate) fn copy_subsets(&self) -> Vec<Vec<SubsetDef>> {
        self.meta.dimensions.iter().map(|d| d.subsets.clone()).collect()
    }

    pub(crate) fn dimension_index(&self, name: &Value) -> Res<usize> {
        let shown = crate::compile::py_str_pub(name);
        if let Some(i) = self.meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(&shown) && !d.deleted && !crate::rights::hides_dimension(&d.name)) {
            return Ok(i);
        }
        let names: Vec<String> = self.meta.dimensions.iter().filter(|d| !d.deleted && !crate::rights::hides_dimension(&d.name)).map(|d| d.name.clone()).collect();
        let near = closest(&shown, &names, 5);
        Err(api_err(format!("There is no dimension '{shown}'."), if near.is_empty() { names } else { near },
                    "Use one of the model's dimensions; describe_model lists them."))
    }

    /// A subset definition checked and resolved by the compiler, against the model document and
    /// the committed aliases (subsets.py define_subset).
    fn define_in(&self, di: usize, name: &str, spec: &Value, doc: Option<&Value>, rn: &crate::renames::Renames) -> Res<SubsetDef> {
        self.define_json_in(di, name, spec, doc, rn).map(def_from_json)
    }

    /// The resolved definition as the compiler writes it (element names already resolved to ids
    /// through the aliases committed now). The commit log keeps this form, so a restart restores
    /// the subset exactly even if aliases change after it was saved.
    /// define_json against a given document (a sandbox's, 8a.3), or the base's.
    fn define_json_in(&self, di: usize, name: &str, spec: &Value, doc: Option<&Value>, rn: &crate::renames::Renames) -> Res<Value> {
        let Some(doc) = doc.or(self.source.as_ref()) else {
            return Err(structure_err("This engine directory was compiled before structure changes, so it has no source.json.", vec![],
                                     "Compile the model again with niisa compile (it keeps your commits only with --discard-commits for now)."));
        };
        // With the base's ledger, so element ids are the engine's (a document edited through MCP
        // lists added elements where they belong, not last).
        let model = crate::compile::parse_model_with(doc, Some(&rn.ledger(&self.base_ledger()))).map_err(from_compile)?;
        let mut aliases: Vec<std::collections::HashMap<String, u32>> = self.meta.dimensions.iter().map(|d| d.attr_aliases.clone()).collect();
        aliases.resize(model.dim_names().len().max(aliases.len()), Default::default());
        crate::compile::define_subset(&model, &aliases, di, name, spec, false).map_err(from_compile)
    }

    /// api.py _apply_structure: one operation on a subsets pool; returns the definition it replaced.
    fn apply_structure(&self, pools: &mut [Vec<SubsetDef>], op: &Value) -> Res<Value> {
        self.apply_structure_in(pools, op, None, &Default::default())
    }

    /// A dimension's position: in the base's meta, or (one a sandbox added) in `doc` compiled.
    fn dim_position(&self, name: &str, doc: Option<&Value>, rn: &crate::renames::Renames) -> Res<usize> {
        if let Some(i) = self.meta.dimensions.iter().position(|d| d.name == name) {
            return Ok(i);
        }
        let Some(doc) = doc.or(self.source.as_ref()) else { return Err(Self::no_document()) };
        let model = crate::compile::parse_model_with(doc, Some(&rn.ledger(&self.base_ledger()))).map_err(from_compile)?;
        model.dim_names().iter().position(|d| d == name).ok_or_else(|| internal_err(format!("no dimension '{name}'")))
    }

    pub(crate) fn apply_structure_in(&self, pools: &mut [Vec<SubsetDef>], op: &Value, doc: Option<&Value>, rn: &crate::renames::Renames) -> Res<Value> {
        let di = self.dim_position(op["dimension"].as_str().unwrap_or_default(), doc, rn)?;
        let name = op["subset"].as_str().unwrap_or_default();
        let pool = &mut pools[di];
        let at = pool.iter().position(|s| normalise(&s.name) == normalise(name));
        let was = at.map_or(Value::Null, |i| pool[i].spec.clone());
        if op["op"] == "delete_subset" {
            if let Some(i) = at {
                pool.remove(i);
            }
            return Ok(was);
        }
        let new = self.define_in(di, name, &op["definition"], doc, rn)?;
        let pool = &mut pools[di];
        match at {
            Some(i) => pool[i] = new,
            None => pool.push(new),
        }
        Ok(was)
    }

    /// api.py _revert_structure: operations that put back the subsets a version changed, for
    /// subsets no later version changed (those are listed in `skipped`).
    pub(crate) fn revert_structure(&self, version: i64, skipped: &mut Vec<Value>, kept: &mut Vec<Value>, rename_to: &Map<String, Value>) -> Res<Vec<Value>> {
        let later: Vec<Vec<String>> =
            self.structure_history.iter().filter(|h| h["version"].as_i64().unwrap_or(0) > version).map(op_key).collect();
        let _ = kept; // additions: undo_additions, after the replay
        let mut undo = Vec::new();
        for h in self.structure_history.iter().filter(|h| h["version"].as_i64() == Some(version) && !is_add_op(h)).rev() {
            if later.contains(&op_key(h)) {
                let entry = op_label(h);
                if !skipped.contains(&entry) {
                    skipped.push(entry);
                }
                continue;
            }
            if let Some(op) = undo_of(h) {
                undo.extend(self.restored_names(op, version, rename_to)?);
            }
        }
        Ok(undo)
    }

    /// api.py _undo_additions (Dec 5, docs/cube-restructure.md): an undo deletes what the commit
    /// added, last added first, through delete_cube and the others in the revert's sandbox `sid`,
    /// so their checks apply. An addition a later commit changed or wrote to stays, listed in
    /// `kept` with the version (the user, Dec 5), and so does a dimension made in that version
    /// holding or used by one that stays; what a dimension made in that version holds goes, or
    /// stays, with it. Returns what it deleted.
    pub(crate) fn undo_additions(&mut self, sid: &str, version: i64, kept: &mut Vec<Value>) -> Res<Vec<Value>> {
        let added = self.additions(version)?;
        let mut made: Vec<(String, Vec<u64>)> =
            added.iter().filter(|a| a.0 == "dimension").map(|a| (normalise(&a.2), a.3.into_iter().collect())).collect();
        for (kind, dim, name, again) in &added {
            let Some(again) = *again else { continue };
            if kind == "element" || kind == "attribute" {
                let d = normalise(dim.as_deref().unwrap_or_default());
                if let Some(m) = made.iter_mut().find(|m| m.0 == d) {
                    m.1.push(again);
                }
            }
            if kind == "cube" {
                // a cube that stays keeps the dimensions it uses
                if let Some(c) = self.meta.cubes.iter().find(|c| c.name == *name) {
                    let names: Vec<String> = c.dims.iter().map(|&d| normalise(&self.meta.dimensions[d].name)).collect();
                    for m in made.iter_mut().filter(|m| names.contains(&m.0)) {
                        m.1.push(again);
                    }
                }
            }
        }
        let mut deleted = Vec::new();
        for (kind, dim, name, again) in added.into_iter().rev() {
            let inside = dim.as_deref().map(normalise);
            if (kind == "element" || kind == "attribute") && inside.as_ref().is_some_and(|d| made.iter().any(|m| &m.0 == d)) {
                continue; // goes, or stays, with the dimension that version made
            }
            let mut again = again;
            if kind == "dimension" {
                if let Some(m) = made.iter().find(|m| m.0 == normalise(&name)) {
                    if let Some(v) = m.1.iter().min() {
                        again = Some(*v);
                    }
                }
            }
            let mut label = Map::new();
            match kind.as_str() {
                "cube" => { label.insert("cube".into(), json!(name)); }
                "dimension" => { label.insert("dimension".into(), json!(name)); }
                k => {
                    label.insert("dimension".into(), json!(dim));
                    label.insert(k.into(), json!(name));
                }
            }
            if let Some(v) = again {
                let mut entry = label.clone();
                entry.insert("changed_again_in".into(), json!(v));
                kept.insert(0, Value::Object(entry));
                continue;
            }
            let mut args = Map::new();
            args.insert("sandbox".into(), json!(sid));
            let out = match kind.as_str() {
                "cube" => {
                    args.insert("cube".into(), json!(name));
                    self.delete_cube(&args)
                }
                "dimension" => {
                    args.insert("dimension".into(), json!(name));
                    self.delete_dimension(&args)
                }
                k => {
                    args.insert("dimension".into(), json!(dim));
                    args.insert(k.into(), json!(name));
                    if k == "element" { self.delete_element(&args) } else { self.delete_attribute(&args) }
                }
            };
            if let Err(e) = out {
                if e.kind != "StructureError" {
                    return Err(e);
                }
                let what = format!("{kind} '{name}'{}", dim.as_ref().map(|d| format!(" of '{d}'")).unwrap_or_default());
                let mut problem = e.problem.clone();
                if let Some(first) = problem.get(0..1) {
                    problem = format!("{}{}", first.to_lowercase(), &problem[1..]);
                }
                return Err(structure_err(format!("Undoing version {version} deletes the {what} it added, but {problem}"), e.options,
                                         "Change or delete those first (save_rule, save_subset), then undo the version again."));
            }
            deleted.insert(0, Value::Object(label));
        }
        Ok(deleted)
    }

    /// api.py _restore_sandbox (Dec 5): every structure change after `version`, undone last first
    /// in sandbox `sid` (which holds the structure alone): an addition deleted by the delete tools,
    /// so their checks apply (the parts of a dimension made since go with it), anything else by
    /// the operation that puts back what it replaced. Operations that bring in no name go in with
    /// one rebuild; those that do, one at a time, with the renames that move deleted objects out
    /// of their names. Returns what it deleted and how many changes it took back.
    pub(crate) fn restore_back_to(&mut self, sid: &str, version: i64) -> Res<(Vec<Value>, usize)> {
        let since: Vec<Value> = self.structure_history.iter().filter(|h| h["version"].as_i64().unwrap_or(0) > version).cloned().collect();
        let s = |v: &Value| v.as_str().unwrap_or_default().to_string();
        let mut new_dims: HashSet<String> = HashSet::new();
        for h in &since {
            match h["op"].as_str().unwrap_or_default() {
                "add_dimension" => { new_dims.insert(normalise(&s(&h["dimension"]))); }
                "rename" if h["kind"] == "dimension" && new_dims.contains(&normalise(&s(&h["from"]))) => { new_dims.insert(normalise(&s(&h["to"]))); }
                _ => {}
            }
        }
        let lower = |p: &str| match p.get(0..1) { Some(f) => format!("{}{}", f.to_lowercase(), &p[1..]), None => p.to_string() };
        let mut pending: Vec<Value> = Vec::new();
        let flush = |api: &mut Self, pending: &mut Vec<Value>| -> Res<()> {
            if pending.is_empty() {
                return Ok(());
            }
            let si = api.sandbox_index(sid)?;
            let mut ops: Vec<Value> = api.sandboxes[si].structure.iter().map(without_was).collect();
            ops.append(pending);
            api.restructure_ops(si, ops, false).map(|_| ()).map_err(|e| {
                if e.kind != "StructureError" && e.kind != "ApiError" {
                    return e;
                }
                structure_err(format!("Restoring version {version} takes back the changes made since, but {}", lower(&e.problem)), e.options,
                              "Change what clashes, then restore again.")
            })
        };
        let mut deleted = Vec::new();
        let mut undone = 0;
        for h in since.iter().rev() {
            let hv = h["version"].as_i64().unwrap_or(0);
            if is_add_op(h) {
                flush(self, &mut pending)?;
                let objects: Vec<(&str, Option<String>, String)> = match h["op"].as_str().unwrap_or_default() {
                    "add_cube" => vec![("cube", None, s(&h["cube"]))],
                    "add_dimension" => vec![("dimension", None, s(&h["dimension"]))],
                    "add_attribute" => vec![("attribute", Some(s(&h["dimension"])), s(&h["attribute"]))],
                    _ => added_names(h).into_iter().map(|n| ("element", Some(s(&h["dimension"])), n)).collect(),
                };
                for (kind, dim, name) in objects.into_iter().rev() {
                    if dim.as_deref().is_some_and(|d| new_dims.contains(&normalise(d))) {
                        continue; // goes with the dimension, made since too
                    }
                    let mut args = Map::new();
                    args.insert("sandbox".into(), json!(sid));
                    let mut label = Map::new();
                    let out = match kind {
                        "cube" => {
                            args.insert("cube".into(), json!(name));
                            label.insert("cube".into(), json!(name));
                            self.delete_cube(&args)
                        }
                        "dimension" => {
                            args.insert("dimension".into(), json!(name));
                            label.insert("dimension".into(), json!(name));
                            self.delete_dimension(&args)
                        }
                        k => {
                            args.insert("dimension".into(), json!(dim));
                            args.insert(k.into(), json!(name));
                            label.insert("dimension".into(), json!(dim));
                            label.insert(k.into(), json!(name));
                            if k == "element" { self.delete_element(&args) } else { self.delete_attribute(&args) }
                        }
                    };
                    if let Err(e) = out {
                        if e.kind != "StructureError" {
                            return Err(e);
                        }
                        let what = format!("{kind} '{name}'{}", dim.as_ref().map(|d| format!(" of '{d}'")).unwrap_or_default());
                        return Err(structure_err(format!("Restoring version {version} deletes the {what} that version {hv} added, but {}", lower(&e.problem)),
                                                 e.options, "Change or delete what still uses it, then restore again."));
                    }
                    deleted.insert(0, Value::Object(label));
                }
                continue;
            }
            let Some(mut op) = undo_of(h) else { continue };
            undone += 1;
            if new_names(&op).is_empty() {
                pending.push(op);
                continue;
            }
            flush(self, &mut pending)?;
            let si = self.sandbox_index(sid)?;
            if let Err(e) = self.restructure(si, &mut op) {
                if e.kind != "StructureError" && e.kind != "ApiError" {
                    return Err(e);
                }
                return Err(structure_err(format!("Restoring version {version} takes back version {hv}'s {}, but {}", s(&h["op"]), lower(&e.problem)),
                                         e.options, "Change what clashes, then restore again."));
            }
        }
        flush(self, &mut pending)?;
        Ok((deleted, undone))
    }

    /// api.py _additions: what commit `version` added, in order: (kind, dimension, name,
    /// changed_again_in), names as they are now; changed_again_in is the first later version
    /// that changed it or wrote to its cells.
    fn additions(&self, version: i64) -> Res<Vec<(String, Option<String>, String, Option<u64>)>> {
        let mut out = Vec::new();
        let history = &self.structure_history;
        let s = |v: &Value| v.as_str().unwrap_or_default().to_string();
        for (i, h) in history.iter().enumerate() {
            if h["version"].as_i64() != Some(version) || !is_add_op(h) {
                continue;
            }
            let objects: Vec<(&str, Option<String>, String)> = match h["op"].as_str().unwrap_or_default() {
                "add_cube" => vec![("cube", None, s(&h["cube"]))],
                "add_dimension" => vec![("dimension", None, s(&h["dimension"]))],
                "add_attribute" => vec![("attribute", Some(s(&h["dimension"])), s(&h["attribute"]))],
                _ => added_names(h).into_iter().map(|n| ("element", Some(s(&h["dimension"])), n)).collect(),
            };
            for (kind, mut dim, mut name) in objects {
                let mut again = None;
                // its names once the undo ran: the version's own renames are undone, later ones stay
                let mut at = (dim.clone(), name.clone());
                for x in &history[i + 1..] {
                    let (hit, d, n) = touches(x, kind, dim, name);
                    (dim, name) = (d, n);
                    let v = x["version"].as_i64().unwrap_or(0);
                    if hit && v > version {
                        again = Some(v as u64);
                        break;
                    }
                    if v > version {
                        let (_, d, n) = touches(x, kind, at.0, at.1);
                        at = (d, n);
                    }
                }
                if again.is_none() {
                    again = self.written_after(kind, at.0.as_deref(), &at.1, version as u64)?;
                }
                out.push((kind.to_string(), at.0, at.1, again));
            }
        }
        Ok(out)
    }

    /// api.py _written_after: the first version after `version` that wrote a cell of an addition
    /// (its cells, its values as an attribute, an element's attribute values), else None.
    fn written_after(&self, kind: &str, dim: Option<&str>, name: &str, version: u64) -> Res<Option<u64>> {
        let m = &self.meta;
        let cube_named = |n: &str| m.cubes.iter().position(|c| c.name == n);
        // per cube, the positions to look at and the element there (None: any cell of the cube)
        let mut want: Vec<(usize, Option<(usize, u32)>)> = Vec::new();
        match kind {
            "cube" => {
                want.extend([name.to_string(), crate::compile::input_cube_name(name)].iter().filter_map(|n| cube_named(n)).map(|c| (c, None)));
            }
            "dimension" => want.extend(cube_named(&crate::meta::attribute_cube_name(name)).map(|c| (c, None))),
            "attribute" => {
                let d = dim.unwrap_or_default();
                if let Some(c) = cube_named(&crate::meta::attribute_cube_name(d)) {
                    if let Some(a) = m.cubes[c].dims.get(1).and_then(|&ad| m.dimensions[ad].find(name)) {
                        want.push((c, Some((1, a))));
                    }
                }
            }
            _ => {
                let Some(di) = m.dimensions.iter().position(|x| x.name == dim.unwrap_or_default()) else { return Ok(None) };
                let Some(e) = m.dimensions[di].find(name) else { return Ok(None) };
                for (c, cm) in m.cubes.iter().enumerate() {
                    for (p, &x) in cm.dims.iter().enumerate() {
                        if x == di {
                            want.push((c, Some((p, e))));
                        }
                    }
                }
            }
        }
        if want.is_empty() {
            return Ok(None);
        }
        let hit = |c: usize, coord: &[u32]| want.iter().any(|&(wc, at)| wc == c && at.map_or(true, |(p, e)| coord.get(p) == Some(&e)));
        let mut first: Option<u64> = None;
        for (key, entries) in self.history.iter() {
            if !hit(key.0, &key.1) {
                continue;
            }
            for x in entries.iter().filter(|x| x.version > version) {
                first = Some(first.map_or(x.version, |f| f.min(x.version)));
            }
        }
        for load in &self.loads {
            if load.version <= version || !want.iter().any(|w| w.0 == load.cube) {
                continue;
            }
            let at: Vec<usize> = (0..load.len()).filter(|&i| load.version_at(i) > version).collect();
            let coords = load.coords_of(&at).map_err(crate::write::internal)?;
            for (i, coord) in at.into_iter().zip(coords) {
                let Some(coord) = coord else { continue };
                if hit(load.cube, &coord) {
                    let v = load.version_at(i);
                    first = Some(first.map_or(v, |f| f.min(v)));
                }
            }
        }
        Ok(first)
    }

    /// api.py _restored_names (Dec 5): a restore of a deleted object that a later commit moved out
    /// of its name (a retirement), after the renames since `version`, then the rename that gives
    /// it its name back (or rename_to's). Refused, naming the holder, when that name is taken.
    fn restored_names(&self, mut op: Value, version: i64, rename_to: &Map<String, Value>) -> Res<Vec<Value>> {
        let (kind, field) = match op["op"].as_str().unwrap_or("") {
            "restore_cube" => ("cube", "cube"),
            "restore_dimension" => ("dimension", "dimension"),
            "restore_attribute" => ("attribute", "attribute"),
            "restore_element" => ("element", "element"),
            _ => return Ok(vec![op]),
        };
        let dname = if kind == "element" || kind == "attribute" { op["dimension"].as_str().map(str::to_string) } else { None };
        let original = op[field].as_str().unwrap_or("").to_string();
        let mut current = original.clone();
        let mut retired = false;
        for h in &self.structure_history {
            if h["version"].as_i64().unwrap_or(0) > version && h["op"] == "rename" && h["kind"] == kind
                && normalise(h["from"].as_str().unwrap_or("")) == normalise(&current)
                && dname.as_ref().map_or(true, |d| normalise(h["dimension"].as_str().unwrap_or("")) == normalise(d)) {
                current = h["to"].as_str().unwrap_or("").to_string();
                retired = retired || h.get("retired").is_some_and(|r| r.as_bool() == Some(true));
            }
        }
        if !retired {
            return Ok(vec![op]);
        }
        let want = rename_to.iter().find(|(k, _)| normalise(k) == normalise(&original)).and_then(|(_, v)| v.as_str()).unwrap_or(&original);
        let want = Self::joined(want);
        let m = &self.meta;
        let holder = match kind {
            "cube" => m.cubes.iter().find(|c| !c.deleted && normalise(&c.name) == normalise(&want)).map(|c| c.name.clone()),
            "dimension" => m.dimensions.iter().find(|d| !d.deleted && normalise(&d.name) == normalise(&want)).map(|d| d.name.clone()),
            _ => m.dimensions.iter().find(|d| dname.as_ref().is_some_and(|n| normalise(&d.name) == normalise(n))).and_then(|d| {
                if kind == "attribute" {
                    d.attributes.iter().find(|a| !d.attr_gone(&a.0) && normalise(&a.0) == normalise(&want)).map(|a| a.0.clone())
                } else {
                    d.elements.iter().find(|e| !e.deleted && normalise(&e.name) == normalise(&want)).map(|e| e.name.clone())
                }
            }),
        };
        let d = dname.clone().unwrap_or_default();
        let label = match kind {
            "element" => format!("Element '{original}' of '{d}'"),
            "attribute" => format!("Attribute '{original}' of '{d}'"),
            "dimension" => format!("Dimension '{original}'"),
            _ => format!("Cube '{original}'"),
        };
        if let Some(holder) = holder {
            return Err(api_err(format!("{label} cannot come back under the name '{want}': the {kind} '{holder}' made since holds it."),
                               vec![format!("rename_to {{\"{original}\": \"...\"}}")],
                               format!("Rename that {kind} first, or pass rename_to with a new name for the restored one, like {{\"{original}\": \"{original} restored\"}}.")));
        }
        op[field] = json!(current);
        let mut back = json!({"op": "rename", "kind": kind});
        if let Some(d) = &dname {
            back["dimension"] = json!(d);
        }
        back["from"] = json!(current);
        back["to"] = json!(want);
        Ok(vec![op, back])
    }

    /// Commit a sandbox's operations to the base, recording each with its version. Returns, per
    /// operation, its history entry and the resolved definition it saved (null for a delete),
    /// which the commit log records (`restore_structure` reads them back).
    pub(crate) fn commit_structure(&mut self, ops: &[Value], version: u64, sandbox: &str) -> Res<Vec<Value>> {
        let mut logged = Vec::new();
        // Subsets are defined against the document with all of the commit's operations (as the
        // reference defines them against the sandbox's model).
        // Dec 10: only when a subset is saved (a copy of the whole document: 0.5 to 1.5 s at full size).
        let final_doc = self.source.as_ref().filter(|_| ops.iter().any(|o| o["op"] == "save_subset"))
            .map(|d| document_with(d, &ops.iter().map(without_was).collect::<Vec<_>>()));
        let final_rn = crate::renames::Renames::of(ops);
        let clean: Vec<Value> = ops.iter().map(without_was).collect();
        // The document changes, so the base's kept parse goes, except (Dec 25) where every
        // operation is an element rename taken as a label: the kept parse is renamed in place
        // (2 s at 1M elements to parse again). NIISA_CHECK_BASE_PARSE parses again on its next
        // use and compares; NIISA_NO_RENAME_KEEP=1 drops it as before.
        let kept = self.compiled.base.lock().unwrap().take();
        if !clean.is_empty() && clean.iter().all(is_name_label) && std::env::var("NIISA_NO_RENAME_KEEP").is_err() {
            if let Some((id, arc)) = kept {
                if let Ok(mut model) = std::sync::Arc::try_unwrap(arc) {
                    if clean.iter().all(|op| model.rename_element(op["dimension"].as_str().unwrap_or_default(),
                                                                   op["from"].as_str().unwrap_or_default(), op["to"].as_str().unwrap_or_default())) {
                        if std::env::var("NIISA_DERIVE_LOG").is_ok() {
                            eprintln!("base parse: renamed in place");
                        }
                        *self.compiled.base.lock().unwrap() = Some((id, std::sync::Arc::new(model)));
                    }
                }
            }
        }
        *self.compiled.ledger.lock().unwrap() = None;
        let replaced = match self.source.as_mut() {
            Some(d) => apply_all(d, &clean),
            None => vec![Value::Null; clean.len()],
        };
        for (op, was) in clean.into_iter().zip(replaced) {
            let mut was = was;
            let mut resolved = Value::Null;
            if op["op"] == "save_subset" {
                let di = self.dim_position(op["dimension"].as_str().unwrap_or_default(), final_doc.as_ref(), &final_rn)?;
                resolved = self.define_json_in(di, op["subset"].as_str().unwrap_or_default(), &op["definition"], final_doc.as_ref(), &final_rn)?;
            }
            if is_subset_op(&op) {
                let mut pools = self.copy_subsets();
                was = self.apply_structure_in(&mut pools, &op, final_doc.as_ref(), &final_rn)?;
                for (d, pool) in self.meta.dimensions.iter_mut().zip(pools) {
                    d.subsets = pool;
                }
            }
            let mut h = Map::new();
            h.insert("version".into(), json!(version));
            h.insert("sandbox".into(), json!(sandbox));
            for (k, v) in op.as_object().unwrap() {
                h.insert(k.clone(), v.clone());
            }
            h.insert("was".into(), was);
            let h = Value::Object(h);
            logged.push(json!([h, resolved]));
            self.structure_history.push(h);
        }
        Ok(logged)
    }

    /// After a restart: apply the committed structure operations the log and state hold, in
    /// order, onto the model's subsets, from their resolved definitions (nothing is checked
    /// again), and restore the history revert and diff_sandbox read.
    pub(crate) fn restore_structure(&mut self, logged: &[Value]) -> Result<(), String> {
        let ops: Vec<Value> = logged.iter().map(|item| item[0].clone()).collect();
        for (at, item) in logged.iter().enumerate() {
            let (h, resolved) = (&item[0], &item[1]);
            if !is_subset_op(h) {
                // Rules, labels (8a.3) and renames (8b.1) are in the document the server compiled at start.
                if !matches!(h["op"].as_str(), Some("save_rule" | "delete_rule" | "save_grant" | "delete_grant" | "save_rights" | "delete_rights" | "set_metadata" | "rename" | "relink" | "move_element" | "delete_element" | "restore_element" | "delete_cube" | "restore_cube" | "delete_dimension" | "restore_dimension" | "save_link" | "delete_link" | "delete_attribute" | "restore_attribute"
                                                  | "add_cube_dimension" | "remove_cube_dimension")) && !is_add_op(h) {
                    return Err(format!("bad structure record: {item}"));
                }
                self.structure_history.push(h.clone());
                continue;
            }
            let dim = h["dimension"].as_str().ok_or("structure record without a dimension")?;
            let dim = crate::renames::Renames::of(&ops[at + 1..]).dimension(dim, false); // renamed since (8b.1)
            let dim = dim.as_str();
            let di = self.meta.dimensions.iter().position(|d| d.name == dim).ok_or(format!("structure record for unknown dimension '{dim}'"))?;
            let name = normalise(h["subset"].as_str().ok_or("structure record without a subset")?);
            let pool = &mut self.meta.dimensions[di].subsets;
            let at = pool.iter().position(|s| normalise(&s.name) == name);
            match (h["op"].as_str(), at) {
                (Some("delete_subset"), Some(i)) => {
                    pool.remove(i);
                }
                (Some("delete_subset"), None) => {}
                (Some("save_subset"), _) if !resolved.is_null() => {
                    let def = def_from_json(resolved.clone());
                    match at {
                        Some(i) => pool[i] = def,
                        None => pool.push(def),
                    }
                }
                _ => return Err(format!("bad structure record: {item}")),
            }
            self.structure_history.push(h.clone());
        }
        Ok(())
    }

    /// Base structure changes since a version, as diff_sandbox lists them.
    pub(crate) fn structure_since(&self, version: u64) -> Vec<&Value> {
        self.structure_history.iter().filter(|h| h["version"].as_u64().unwrap_or(0) > version).collect()
    }

    /// api.py _grants_in: a dimension's grants as the sandbox's document has them (security step 1a).
    fn grants_in(&self, si: usize, dimension: &str) -> Res<Vec<Value>> {
        let doc = self.sandbox_document(si)?;
        let d = doc["dimensions"].as_array().into_iter().flatten()
            .find(|x| normalise(&crate::compile::py_str_pub(x.get("name").unwrap_or(&Value::Null))) == normalise(dimension));
        Ok(d.and_then(|d| d.get("grants")).and_then(|g| g.as_array()).cloned().unwrap_or_default())
    }

    // ----- save_grant (security step 1a) ----------------------------------------------------
    pub fn save_grant(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        let arg = |k: &str| args.get(k).filter(|v| !v.is_null());
        let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
        let dname = self.meta.dimensions[di].name.clone();
        let role = match arg("role").and_then(Value::as_str) {
            Some(r) if !r.trim().is_empty() => r.split_whitespace().collect::<Vec<_>>().join(" "),
            _ => return Err(api_err("Name the role the grant is for.", vec!["role".into()],
                                    "Give the name of a role of the server's access store, such as \"APAC planners\".")),
        };
        let (element, subset, attribute) = (arg("element"), arg("subset"), arg("attribute"));
        if element.is_some() as u8 + subset.is_some() as u8 + attribute.is_some() as u8 > 1 {
            return Err(api_err("Give one of an element, a subset or an attribute; none gives a right on the dimension itself.", vec!["element".into(), "subset".into(), "attribute".into()],
                               r#"Write {"element": "APAC"} for one element and what is under it, {"subset": "Open Months"}, {"attribute": "Salary"}, or none with right none to hide the dimension."#));
        }
        let whole = element.is_none() && subset.is_none() && attribute.is_none(); // step 5a: a right on the dimension itself
        let delete = truthy(args.get("delete"));
        let right = arg("right");
        if delete && right.is_some() {
            return Err(api_err("Give a right, or delete: true, not both.", vec!["right".into(), "delete".into()],
                               "Pass right to give or change the grant, or delete: true alone to take it away."));
        }
        if !delete && whole && !right.and_then(Value::as_str).is_some_and(|r| crate::compile::DIMENSION_RIGHTS.contains(&r)) {
            return Err(api_err(format!("A right on the dimension itself is none, read or maintain, not {}.", crate::write::py_repr(right.unwrap_or(&Value::Null))),
                               crate::compile::DIMENSION_RIGHTS.iter().map(|r| r.to_string()).collect(),
                               "Give none (the dimension and every cube that uses it hidden), read, or maintain (change its elements), or name an element or a subset."));
        }
        if !delete && attribute.is_some() && !right.and_then(Value::as_str).is_some_and(|r| crate::compile::ATTRIBUTE_RIGHTS.contains(&r)) {
            return Err(api_err(format!("A right on an attribute is none or read, not {}.", crate::write::py_repr(right.unwrap_or(&Value::Null))),
                               crate::compile::ATTRIBUTE_RIGHTS.iter().map(|r| r.to_string()).collect(),
                               "Give none (the attribute hidden) or read; writing attribute values follows the dimension."));
        }
        if !delete && !whole && attribute.is_none() && !right.and_then(Value::as_str).is_some_and(|r| crate::compile::GRANT_RIGHTS.contains(&r)) {
            return Err(api_err(format!("right must be one of none, read, write, not {}.", crate::write::py_repr(right.unwrap_or(&Value::Null))),
                               crate::compile::GRANT_RIGHTS.iter().map(|r| r.to_string()).collect(), "Give none (hidden), read or write."));
        }
        let (kind, name) = if whole {
            ("dimension", String::new())
        } else if let Some(a) = attribute {
            let given = crate::compile::py_str_pub(a);
            let d = &self.meta.dimensions[di];
            let live: Vec<String> = d.attributes.iter().filter(|x| !d.attr_gone(&x.0)).map(|x| x.0.clone()).collect();
            match live.iter().find(|x| normalise(x) == normalise(&given)) {
                Some(x) => ("attribute", x.clone()),
                None => return Err(api_err(format!("Dimension '{dname}' has no attribute '{given}'."), if live.is_empty() { vec!["(no attributes)".into()] } else { live },
                                           "Name one of its attributes.")),
            }
        } else if let Some(e) = element {
            let dims = self.side_dims(si);
            let dim = &dims[di];
            let id = Self::resolve(dim, &crate::compile::py_str_pub(e))?;
            ("element", dim.elements[id as usize].name.clone())
        } else {
            let given = crate::compile::py_str_pub(subset.unwrap()).split_whitespace().collect::<Vec<_>>().join(" ");
            let overlay = self.sandboxes[si].overlay;
            let pool = self.subset_pool(Some(overlay), di);
            let names: Vec<String> = pool.iter().filter(|x| x.scope == "shared").map(|x| x.name.clone()).collect();
            let Some(found) = pool.iter().find(|x| normalise(&x.name) == normalise(&given)) else {
                let mut opts = crate::meta::closest(&given, &names, 5);
                if opts.is_empty() {
                    opts = names.into_iter().take(10).collect();
                }
                return Err(api_err(format!("Dimension '{dname}' has no subset '{given}'."), opts, "Name one of its subsets, or save the subset first."));
            };
            if found.scope != "shared" {
                return Err(api_err(format!("Subset '{}' of '{dname}' is private: a private subset cannot carry rights.", found.name), vec![],
                                   "Grant to an element, or to a shared subset."));
            }
            if found.data.is_some() {
                return Err(api_err(format!("Subset '{}' of '{dname}' has a data stage: a number changing must not change who can see what.", found.name), vec![],
                                   "Grant to an element, or to a subset without a data stage."));
            }
            ("subset", found.name.clone())
        };
        let grants = self.grants_in(si, &dname)?;
        let role_of = |g: &Value| crate::compile::py_str_pub(g.get("role").unwrap_or(&Value::Null));
        let have = grants.iter().find(|g| grant_target(g) == (kind, normalise(&name)) && normalise(&role_of(g)) == normalise(&role)).cloned();
        if delete && have.is_none() {
            let on = |g: &Value| ["element", "subset", "attribute"].iter().find_map(|k| g.get(*k).map(|t| format!("{k} '{}'", crate::compile::py_str_pub(t))))
                .unwrap_or_else(|| "the dimension itself".to_string());
            let mut mine: Vec<String> = grants.iter().filter(|g| normalise(&role_of(g)) == normalise(&role)).map(on).collect();
            if mine.is_empty() {
                mine.push("(no grants for this role)".into());
            }
            let target = if whole { "the dimension itself".to_string() } else { format!("{kind} '{name}'") };
            return Err(api_err(format!("Role '{role}' has no grant on {target} of '{dname}'."), mine, "Name one of its grants listed, or give one with right."));
        }
        let mut op = Map::new();
        op.insert("op".into(), json!(if delete { "delete_grant" } else { "save_grant" }));
        op.insert("dimension".into(), json!(dname));
        op.insert("role".into(), if delete { json!(role_of(have.as_ref().unwrap())) } else { json!(role) });
        if !whole {
            op.insert(kind.into(), json!(name));
        }
        if !delete {
            op.insert("right".into(), right.unwrap().clone());
        }
        let mut op = Value::Object(op);
        self.restructure(si, &mut op)?;
        self.sandboxes[si].work_mut().validated = None;
        let verb = if delete { "Removed" } else { "Saved" };
        let result = json!({"context": self.context(None, Some(&sid))?, "changes": [op],
                            "note": format!("{verb} in sandbox {sid}: describe_model with document: true in this sandbox shows the dimension's grants; commit_sandbox makes it part of the model. Grants hide the elements a caller cannot read from names, search, describe_model, reads and exports, and limit which cells it may read and write.")});
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    // ----- save_rights (security step 4a) -------------------------------------------------------
    pub fn save_rights(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        let arg = |k: &str| args.get(k).filter(|v| !v.is_null());
        let role = match arg("role").and_then(Value::as_str) {
            Some(r) if !r.trim().is_empty() => r.split_whitespace().collect::<Vec<_>>().join(" "),
            _ => return Err(api_err("Name the role the rights rule is for.", vec!["role".into()],
                                    "Give the name of a role of the server's access store, such as \"Planners\".")),
        };
        let ci = self.cube(args.get("cube").unwrap_or(&Value::Null))?;
        let cname = self.meta.cubes[ci].name.clone();
        if self.meta.cubes[ci].kind != "model" {
            return Err(api_err(format!("Cube '{cname}' is not a model cube: rights rules cover the cells of model cubes."), vec![], "Name one of the model's own cubes."));
        }
        let delete = truthy(args.get("delete"));
        let rule = arg("rule");
        if delete && rule.is_some() {
            return Err(api_err("Give a rule, or delete: true, not both.", vec!["rule".into(), "delete".into()],
                               "Pass rule to give or change the rights rule, or delete: true alone to take it away."));
        }
        if !delete && !rule.and_then(Value::as_str).is_some_and(|r| !r.trim().is_empty()) {
            return Err(api_err("Give the rights rule.", vec!["rule".into()], r#"Write the right as a rule, such as "if(Status![Closed] = 1, \"read\", \"write\")"."#));
        }
        let mut named = Map::new();
        if let Some(sl) = arg("slice") {
            let Some(sl) = sl.as_object() else {
                return Err(api_err("slice is an object of dimension: element.", vec!["slice".into()], r#"Write {"Version": "Actual"}."#));
            };
            let dims = self.side_dims(si);
            let cdims = self.meta.cubes[ci].dims.clone();
            let dnames: Vec<String> = cdims.iter().map(|&d| dims[d].name.clone()).collect();
            for (dname, ename) in sl {
                let Some(pos) = dnames.iter().position(|n| normalise(n) == normalise(dname)) else {
                    let mut opts = crate::meta::closest(dname, &dnames, 5);
                    if opts.is_empty() {
                        opts = dnames.clone();
                    }
                    return Err(api_err(format!("Cube '{cname}' has no dimension '{dname}'."), opts, "Name one of the cube's dimensions."));
                };
                let dim = &dims[cdims[pos]];
                let id = Self::resolve(dim, &crate::compile::py_str_pub(ename))?;
                named.insert(dim.name.clone(), json!(dim.elements[id as usize].name));
            }
        }
        let deciders = arg("deciders");
        if deciders.is_some_and(|d| !d.as_array().is_some_and(|a| a.iter().all(|x| x.as_str().is_some_and(|s| !s.trim().is_empty())))) {
            return Err(api_err("deciders is a list of role names.", vec!["deciders".into()], r#"Write ["Close managers"]."#));
        }
        let mut where_ = Map::new();
        where_.insert("role".into(), json!(role));
        where_.insert("cube".into(), json!(cname));
        if !named.is_empty() {
            where_.insert("slice".into(), Value::Object(named.clone()));
        }
        let doc = self.sandbox_document(si)?;
        let rights: Vec<Value> = doc["rights"].as_array().cloned().unwrap_or_default();
        let key = rights_key(&Value::Object(where_.clone()));
        let have = rights.iter().find(|r| rights_key(r) == key).cloned();
        if delete && have.is_none() {
            let mut mine: Vec<String> = rights.iter().filter(|r| r["role"].as_str().is_some_and(|x| normalise(x) == normalise(&role)))
                .map(|r| format!("cube '{}'", crate::compile::py_str_pub(&r["cube"])) + &r["slice"].as_object().filter(|m| !m.is_empty()).map_or(String::new(), |m| format!(" ({})", slice_text(m))))
                .collect();
            if mine.is_empty() {
                mine.push("(no rights rules for this role)".into());
            }
            let shown = if named.is_empty() { String::new() } else { format!(" ({})", slice_text(&named)) };
            return Err(api_err(format!("Role '{role}' has no rights rule on cube '{cname}'{shown}."), mine, "Name one of its rights rules listed, or give one with rule."));
        }
        let mut op = Map::new();
        op.insert("op".into(), json!(if delete { "delete_rights" } else { "save_rights" }));
        op.insert("role".into(), if delete { have.as_ref().unwrap()["role"].clone() } else { json!(role) });
        op.insert("cube".into(), json!(cname));
        if !named.is_empty() {
            op.insert("slice".into(), Value::Object(named));
        }
        if !delete {
            op.insert("rule".into(), json!(rule.and_then(Value::as_str).unwrap().split_whitespace().collect::<Vec<_>>().join(" ")));
            if let Some(d) = deciders.and_then(Value::as_array).filter(|a| !a.is_empty()) {
                op.insert("deciders".into(), json!(d.iter().map(|x| x.as_str().unwrap().split_whitespace().collect::<Vec<_>>().join(" ")).collect::<Vec<_>>()));
            }
        }
        let mut op = Value::Object(op);
        self.restructure(si, &mut op)?;
        self.sandboxes[si].work_mut().validated = None;
        let verb = if delete { "Removed" } else { "Saved" };
        let result = json!({"context": self.context(None, Some(&sid))?, "changes": [op],
                            "note": format!("{verb} in sandbox {sid}: describe_model in this sandbox lists the rights rules and the dimensions each varies over; commit_sandbox makes it part of the model.")});
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    // ----- save_subset ----------------------------------------------------------------------
    pub fn save_subset(&mut self, args: &Map<String, Value>) -> Res<Value> {
        if crate::rights::private_save("save_subset", args) {
            return self.save_private(args); // step 5d
        }
        let sandbox = args.get("sandbox").filter(|s| truthy(Some(s))).map(as_str);
        let Some(sid) = sandbox else {
            return Err(structure_err("Structure changes go in a sandbox.", vec!["sandbox".into()],
                                     "Call create_sandbox, pass its id as sandbox, review with diff_sandbox, then commit_sandbox."));
        };
        self.sandbox(&sid)?;
        let op_id = args.get("op_id").filter(|o| truthy(Some(o))).map(|o| o.to_string());
        if let Some(prev) = op_id.as_ref().and_then(|k| self.sandbox(&sid).ok()?.work().ops.get(k).cloned()) {
            let mut r = prev;
            r["replayed"] = json!(true);
            return Ok(r);
        }
        let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
        let dname = self.meta.dimensions[di].name.clone();
        let name = crate::compile::py_str_pub(args.get("name").unwrap_or(&Value::Null)).split_whitespace().collect::<Vec<_>>().join(" ");
        if name.is_empty() {
            return Err(model_err(format!("Dimension '{dname}' has a subset with an empty name."), vec![], "Give every subset a name."));
        }
        let private = crate::rights::PRIVATE_SAVE.with(|p| p.get()); // step 5d: save_private's own key
        let definition_given = args.get("definition").filter(|d| !d.is_null());
        if crate::meta::is_system_name(&name) && !(private && (truthy(args.get("delete")) || definition_given.is_some_and(|d| crate::subsets::private_key_ok(&name, d)))) {
            let standard: Vec<String> = self.meta.dimensions[di].subsets.iter().filter(|s| s.standard).map(|s| s.name.clone()).collect();
            return Err(model_err(format!("Subset '{name}' of '{dname}' starts with '#_', which is reserved for the standard subsets."), standard,
                                 "Choose a name that does not start with '#_'; the standard subsets are generated for you."));
        }
        let delete = truthy(args.get("delete"));
        let definition = args.get("definition").filter(|d| !d.is_null());
        if delete && definition.is_some() {
            return Err(api_err("Give a definition, or delete: true, not both.", vec!["definition".into(), "delete".into()],
                               "Pass definition to create or replace the subset, or delete: true alone to delete it."));
        }
        if !delete && definition.is_none() {
            return Err(api_err("Give the subset's definition, or delete: true to delete it.", vec!["definition".into(), "delete".into()],
                               r#"Write definition like {"hierarchy": {"below": "Group", "leaves": true}}."#));
        }
        let overlay = self.sandbox(&sid)?.overlay;
        let pool = self.subset_pool(Some(overlay), di);
        let existing = pool.iter().find(|s| normalise(&s.name) == normalise(&name)).cloned();
        if delete && existing.is_none() {
            self.find_subset_in(di, &json!(name), pool)?;
        }
        let si = self.sandboxes.iter().position(|s| s.id == sid).unwrap();
        // security step 1a: a subset that carries grants is not deleted, nor given a data stage
        let held = existing.as_ref().map_or(name.clone(), |e| e.name.clone());
        let roles: Vec<String> = self.grants_in(si, &dname)?.iter()
            .filter(|g| g.get("subset").is_some_and(|x| normalise(&crate::compile::py_str_pub(x)) == normalise(&held)))
            .map(|g| crate::compile::py_str_pub(g.get("role").unwrap_or(&Value::Null))).collect();
        if !roles.is_empty() && (delete || definition.is_some_and(|d| d.get("data").is_some())) {
            let why = if delete { "delete it" } else { "give it a data stage (a number changing must not change who can see what)" };
            return Err(structure_err(format!("Subset '{held}' of '{dname}' carries grants (roles {}), so you cannot {why}.", roles.join(", ")), roles,
                                     "Remove its grants first: save_grant with the role, the subset and delete: true."));
        }
        let side_doc = self.sandboxes[si].side.and_then(|s| self.sides[&s].doc.clone());
        let side_rn = self.sandboxes[si].side.map(|s| self.side_renames(&self.sides[&s].engine.model)).unwrap_or_default();
        let mut op = if delete {
            json!({"op": "delete_subset", "dimension": dname, "subset": existing.as_ref().unwrap().name})
        } else {
            self.define_in(di, &name, definition.unwrap(), side_doc.as_ref(), &side_rn)?; // check it before recording anything
            json!({"op": "save_subset", "dimension": dname, "subset": name, "definition": definition.unwrap()})
        };
        if self.needs_model(std::slice::from_ref(&op)) || self.sandboxes[si].side.is_some() {
            self.restructure(si, &mut op)?; // a rule targets it: the rules compile again (and are checked against the inputs)
        } else {
            let mut pools = std::mem::take(&mut self.sandboxes[si].subsets);
            let was = self.apply_structure(&mut pools, &op);
            self.sandboxes[si].subsets = pools;
            op["was"] = was?;
            self.sandboxes[si].structure.push(op.clone());
        }
        self.sandboxes[si].work_mut().validated = None;
        let verb = if delete { "Deleted" } else { "Saved" };
        let result = json!({"context": self.context(None, Some(&sid))?, "changes": [op],
                            "note": format!("{verb} in sandbox {sid}: read_slice and describe_model with this sandbox see it; commit_sandbox makes it part of the model.")});
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }
}

impl<K: Key> Api<K> {
    /// api.py _save_private (security step 5d): save_subset of a private subset, straight to the
    /// model, for any principal with read on it. Its owner is the caller; its name is the
    /// caller's own, apart from other owners' private subsets, and not that of a shared subset it sees.
    fn save_private(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let op_id = args.get("op_id").cloned().unwrap_or(Value::Null);
        if truthy(Some(&op_id)) {
            if let Some(done) = self.direct_ops.get(&crate::write::op_key(&op_id)) {
                let mut r = done.clone();
                r["replayed"] = json!(true);
                return Ok(r);
            }
        }
        let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
        let dname = self.meta.dimensions[di].name.clone();
        let name = crate::compile::py_str_pub(args.get("name").unwrap_or(&Value::Null)).split_whitespace().collect::<Vec<_>>().join(" ");
        if name.is_empty() {
            return Err(model_err(format!("Dimension '{dname}' has a subset with an empty name."), vec![], "Give every subset a name."));
        }
        let delete = truthy(args.get("delete"));
        let definition = args.get("definition").filter(|d| !d.is_null()).cloned();
        if delete && definition.is_some() {
            return Err(api_err("Give a definition, or delete: true, not both.", vec!["definition".into(), "delete".into()],
                               "Pass definition to create or replace the subset, or delete: true alone to delete it."));
        }
        let view = self.seen_subsets(None, di).into_owned();
        let found = view.iter().find(|s| normalise(&s.name) == normalise(&name)).cloned();
        let me = crate::rights::principal();
        let (key, spec) = if delete {
            let Some(f) = found else {
                self.find_subset_in(di, &json!(name), &view)?;
                unreachable!()
            };
            let mine = f.scope == "private" && f.owner.as_ref().is_some_and(|o| me.as_ref().is_none_or(|m| normalise(o) == normalise(m)));
            if !mine {
                return Err(structure_err(format!("Subset '{name}' of '{dname}' is shared: deleting it is a structure change, in a sandbox."), vec!["sandbox".into()],
                                         "Call create_sandbox, pass its id as sandbox, then commit_sandbox (model admin)."));
            }
            // its key as held: the base pool's entry of this owner and label
            let held = self.subset_pool(None, di).iter().find(|s| s.scope == "private" && s.owner == f.owner && normalise(&crate::subsets::subset_label(s)) == normalise(&f.name))
                .map_or(f.name.clone(), |s| s.name.clone());
            (held, Value::Null)
        } else {
            let def = definition.clone().unwrap_or(Value::Null);
            let owner = me.clone().or_else(|| def.get("owner").and_then(Value::as_str).map(String::from)).filter(|o| !o.is_empty());
            let Some(owner) = owner else {
                return Err(api_err("A private subset belongs to a principal, and this call has none.", vec!["owner".into()],
                                   "Give owner in the definition, or save a shared subset in a sandbox."));
            };
            if let Some(f) = found.as_ref().filter(|f| f.scope != "private") {
                return Err(model_err(format!("Dimension '{dname}' has a shared subset '{}'.", f.name), vec![], "Give your private subset another name."));
            }
            let mut spec = def.as_object().cloned().unwrap_or_default();
            spec.insert("scope".into(), json!("private"));
            spec.insert("owner".into(), json!(owner));
            let spec = Value::Object(spec);
            self.private_names(di, &spec)?;
            (crate::subsets::private_key(&owner, &name), spec)
        };
        crate::rights::PRIVATE_SAVE.with(|p| p.set(true));
        let mut named = Map::new();
        named.insert("name".into(), json!("private subset"));
        let sid = match self.create_sandbox(&named) {
            Ok(v) => v["sandbox"].as_str().unwrap().to_string(),
            Err(e) => {
                crate::rights::PRIVATE_SAVE.with(|p| p.set(false));
                return Err(e);
            }
        };
        let attempt = (|| -> Res<Value> {
            let mut call = Map::new();
            call.insert("sandbox".into(), json!(sid));
            call.insert("dimension".into(), json!(dname));
            call.insert("name".into(), json!(key));
            if delete {
                call.insert("delete".into(), json!(true));
            } else {
                call.insert("definition".into(), spec.clone());
            }
            self.save_subset(&call)?;
            if !delete {
                let overlay = self.sandbox(&sid)?.overlay;
                let s = self.subset_pool(Some(overlay), di).iter().find(|s| normalise(&s.name) == normalise(&key)).cloned();
                if s.is_some_and(|s| self.subset_hidden(di, &s)) {
                    return Err(api_err(format!("The definition of subset '{name}' reads cells you cannot read."), vec![], "Read a cube and cells your roles give read on."));
                }
            }
            self.commit_sandbox(&json!(sid))
        })();
        crate::rights::PRIVATE_SAVE.with(|p| p.set(false));
        let done = match attempt {
            Ok(d) => d,
            Err(e) => {
                if let Ok(i) = self.sandbox_index(&sid) {
                    let sb = self.sandboxes.remove(i);
                    self.drop_overlay(sb.overlay);
                }
                return Err(e);
            }
        };
        let mut op = json!({"op": if delete { "delete_subset" } else { "save_subset" }, "dimension": dname, "subset": name});
        if !delete {
            op["definition"] = definition.unwrap_or(Value::Null);
        }
        op["scope"] = json!("private");
        let verb = if delete { "Deleted" } else { "Saved" };
        let result = json!({"context": self.context(None, None)?, "changes": [op], "committed_version": done["version"],
                            "note": format!("{verb} your private subset: only you see it.")});
        if truthy(Some(&op_id)) {
            self.direct_ops.insert(crate::write::op_key(&op_id), result.clone());
        }
        Ok(result)
    }

    /// api.py _private_names: the names a private subset's definition gives, checked as the
    /// caller sees the model: an element, attribute or cube it may not see is unknown.
    fn private_names(&self, di: usize, spec: &Value) -> Res<()> {
        let dim = &self.meta.dimensions[di];
        if let Some(h) = spec.get("hierarchy").and_then(Value::as_object) {
            for k in ["below", "above"] {
                if let Some(v) = h.get(k) {
                    Self::resolve(dim, &crate::compile::py_str_pub(v))?;
                }
            }
        }
        if let Some(list) = spec.get("picklist").and_then(|p| p.get("elements")).and_then(Value::as_array) {
            for e in list {
                Self::resolve(dim, &crate::compile::py_str_pub(e))?;
            }
        }
        let attrs: Vec<String> = dim.attributes.iter().map(|a| a.0.clone()).filter(|a| !dim.attr_gone(a) && !crate::rights::hides_attribute(&dim.name, a)).collect();
        let mut named: Vec<String> = Vec::new();
        if let Some(on) = spec.get("text").and_then(|t| t.get("on")) {
            let on = crate::compile::py_str_pub(on);
            if normalise(&on) != "name" {
                named.push(on);
            }
        }
        if let Some(w) = spec.get("where").and_then(Value::as_object) {
            named.extend(w.keys().cloned());
        }
        if let Some(a) = spec.get("sort").and_then(|o| o.get("attribute")).filter(|a| !a.is_null()) {
            named.push(crate::compile::py_str_pub(a));
        }
        for a in named {
            if !attrs.iter().any(|x| normalise(x) == normalise(&a)) {
                return Err(model_err(format!("Dimension '{}' has no attribute '{a}'.", dim.name),
                                     if attrs.is_empty() { vec!["(no attributes)".into()] } else { attrs.clone() }, "Use one of its attributes (listed)."));
            }
        }
        let seen: Vec<usize> = (0..self.meta.cubes.len()).filter(|&c| {
            let x = &self.meta.cubes[c];
            (x.kind == "model" || x.kind == "link") && !x.deleted && !crate::rights::hides_cube(&self.dim_names(c)) && crate::rights::reads_cube(&x.name, &self.dim_names(c))
        }).collect();
        for stage in [spec.get("data"), spec.get("sort")].into_iter().flatten() {
            let Some(cube) = stage.get("cube") else { continue };
            let cube = crate::compile::py_str_pub(cube);
            let Some(&c) = seen.iter().find(|&&c| normalise(&self.meta.cubes[c].name) == normalise(&cube)) else {
                return Err(model_err(format!("There is no cube '{cube}'."), seen.iter().map(|&c| self.meta.cubes[c].name.clone()).collect(), "Use one of the model's cubes."));
            };
            for (dn, en) in stage.get("cell").and_then(Value::as_object).into_iter().flatten() {
                if let Some(p) = (0..self.meta.cubes[c].dims.len()).find(|&p| normalise(&self.dim(c, p).name) == normalise(dn)) {
                    let d = self.dim(c, p);
                    if !crate::rights::hides_dimension(&d.name) {
                        Self::resolve(d, &crate::compile::py_str_pub(en))?;
                    }
                }
            }
        }
        Ok(())
    }
}

// ----- 8a.3: rules and labels, on the model document ---------------------------------------------
//
// As niisa_ref/structure.py. A sandbox whose operations change the compiled model (rules, labels,
// a subset a rule targets) gets its own Side: an engine built from its inputs under the model the
// base document with its operations compiles to (with the base's ledger, so ids stay), and that
// model's meta. Reads in the sandbox use them; commit makes them the base.

pub(crate) const SUBSET_OPS: [&str; 2] = ["save_subset", "delete_subset"];
pub(crate) const GRANT_OPS: [&str; 2] = ["save_grant", "delete_grant"];
pub(crate) const RIGHTS_OPS: [&str; 2] = ["save_rights", "delete_rights"];
/// rules.py compile_rights: a rights rule compiles as this rule of its cube.
const RIGHTS_PREFIX: &str = "rule rights for all: [] = ";

pub(crate) fn is_rights_op(op: &Value) -> bool {
    op["op"].as_str().is_some_and(|o| RIGHTS_OPS.contains(&o))
}

/// structure.py slice_key: a rights rule's slice as names compare.
fn slice_key(sl: &Value) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = sl.as_object().into_iter().flatten()
        .map(|(k, v)| (normalise(k), normalise(&crate::compile::py_str_pub(v)))).collect();
    out.sort();
    out
}

/// structure.py rights_key: which cells of which cube a rights rule covers, for which role.
pub(crate) fn rights_key(r: &Value) -> (String, String, Vec<(String, String)>) {
    (normalise(&crate::compile::py_str_pub(&r["role"])), normalise(&crate::compile::py_str_pub(&r["cube"])), slice_key(&r["slice"]))
}

/// api.py _slice_text: a slice in a message, "Version: Actual, Entity: AU01".
fn slice_text(sl: &Map<String, Value>) -> String {
    sl.iter().map(|(k, v)| format!("{k}: {}", crate::compile::py_str_pub(v))).collect::<Vec<_>>().join(", ")
}

/// structure.py rights_entry: a rights rule as the document holds it, from a save_rights.
fn rights_entry(op: &Value) -> Value {
    let mut m = Map::new();
    m.insert("role".into(), op["role"].clone());
    m.insert("cube".into(), op["cube"].clone());
    if op["slice"].as_object().is_some_and(|x| !x.is_empty()) {
        m.insert("slice".into(), op["slice"].clone());
    }
    m.insert("rule".into(), op["rule"].clone());
    if op["deciders"].as_array().is_some_and(|x| !x.is_empty()) {
        m.insert("deciders".into(), op["deciders"].clone());
    }
    Value::Object(m)
}

pub(crate) fn is_grant_op(op: &Value) -> bool {
    GRANT_OPS.contains(&op["op"].as_str().unwrap_or_default())
}

/// grants.py grant_target: what a grant (or grant operation) is on, normalised: ("element",
/// name), ("subset", name) or ("dimension", "") for a right on the dimension itself (step 5a).
pub(crate) fn grant_target(g: &Value) -> (&'static str, String) {
    for k in ["element", "subset", "attribute"] {
        if let Some(t) = g.get(k) {
            return (k, normalise(&crate::compile::py_str_pub(t)));
        }
    }
    ("dimension", String::new())
}

/// grants.py grant_on: puts what `from` is on (its element or subset; nothing for a right on the
/// dimension itself) into `m`.
pub(crate) fn put_grant_on(m: &mut Map<String, Value>, from: &Value) {
    for k in ["element", "subset", "attribute"] {
        if let Some(t) = from.get(k) {
            m.insert(k.into(), t.clone());
            return;
        }
    }
}
const RULE_OPS: [&str; 2] = ["save_rule", "delete_rule"];
pub(crate) const ADD_OPS: [&str; 4] = ["add_dimension", "add_elements", "add_attribute", "add_cube"];

pub(crate) fn is_add_op(op: &Value) -> bool {
    ADD_OPS.contains(&op["op"].as_str().unwrap_or_default())
}

/// The element a line of an outline names, without its indent and weight prefix.
pub(crate) fn outline_name(line: &str) -> String {
    let text = line.trim();
    match text.chars().next() {
        Some('-' | '~' | '+') => text[1..].trim().to_string(),
        Some('*') => text[1..].split_once(' ').map_or("", |(_, r)| r).trim().to_string(),
        _ => text.to_string(),
    }
}

pub(crate) fn outline_depth(line: &str) -> usize {
    (line.len() - line.trim_start_matches(' ').len()) / 2
}

fn is_blank(line: &str) -> bool {
    line.trim().is_empty()
}

/// The names an add_elements operation lists, in order.
/// structure.py new_names: the names an operation brings in, as (kind, dimension, name): what it
/// adds, or what it renames to (Dec 5: a deleted object holding one gives it up first).
pub(crate) fn new_names(op: &Value) -> Vec<(&'static str, String, String)> {
    let s = |k: &str| op.get(k).and_then(|v| v.as_str()).unwrap_or("").to_string();
    match op.get("op").and_then(|o| o.as_str()).unwrap_or("") {
        "add_cube" => vec![("cube", String::new(), s("cube"))],
        "add_dimension" => vec![("dimension", String::new(), s("dimension"))],
        "add_attribute" => vec![("attribute", s("dimension"), s("attribute"))],
        "add_elements" => added_names(op).into_iter().map(|n| ("element", s("dimension"), n)).collect(),
        "rename" => match s("kind").as_str() {
            "element" => vec![("element", s("dimension"), s("to"))],
            "attribute" => vec![("attribute", s("dimension"), s("to"))],
            "dimension" => vec![("dimension", String::new(), s("to"))],
            "cube" => vec![("cube", String::new(), s("to"))],
            _ => vec![],
        },
        _ => vec![],
    }
}

pub(crate) fn added_names(op: &Value) -> Vec<String> {
    op["elements"].as_array().into_iter().flatten().filter_map(|l| l.as_str()).filter(|l| !is_blank(l)).map(outline_name).collect()
}

pub(crate) fn is_subset_op(op: &Value) -> bool {
    SUBSET_OPS.contains(&op["op"].as_str().unwrap_or_default())
}

fn is_rule_op(op: &Value) -> bool {
    RULE_OPS.contains(&op["op"].as_str().unwrap_or_default())
}

fn rule_text(entry: &Value) -> String {
    match entry {
        Value::Object(m) => m.get("rule").and_then(|r| r.as_str()).unwrap_or_default().to_string(),
        Value::String(s) => s.clone(),
        other => crate::compile::py_str_pub(other),
    }
}

pub(crate) fn rule_name(entry: &Value) -> Option<String> {
    static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let re = RE.get_or_init(|| regex::Regex::new(r"^\s*rule\s+([A-Za-z_]\w*)").unwrap());
    re.captures(&rule_text(entry)).map(|c| c[1].to_string())
}

fn target_kind(t: &Value) -> &'static str {
    if t.get("attribute").is_some() {
        "attribute"
    } else if t.get("element").is_some() {
        "element"
    } else if t.get("dimension").is_some() {
        "dimension"
    } else if t.get("cube").is_some() {
        "cube"
    } else {
        "model"
    }
}

/// What an operation is about: two operations with the same key change the same thing.
pub(crate) fn op_key(op: &Value) -> Vec<String> {
    let s = |v: &Value| v.as_str().unwrap_or_default().to_string();
    if is_add_op(op) {
        let kind = s(&op["op"]);
        let name = if kind == "add_cube" { s(&op["cube"]) } else { s(&op["dimension"]) };
        let rest = match kind.as_str() {
            "add_attribute" => s(&op["attribute"]),
            "add_elements" => added_names(op).iter().map(|n| normalise(n)).collect::<Vec<_>>().join(","),
            _ => String::new(),
        };
        return vec!["add".into(), kind, normalise(&name), rest];
    }
    if is_subset_op(op) {
        return vec!["subset".into(), s(&op["dimension"]), normalise(&s(&op["subset"]))];
    }
    if is_rule_op(op) {
        return vec!["rule".into(), s(&op["cube"]), normalise(&s(&op["rule"]))];
    }
    if is_grant_op(op) {
        let (kind, name) = grant_target(op);
        return vec!["grant".into(), normalise(&s(&op["dimension"])), normalise(&s(&op["role"])), kind.into(), name];
    }
    if is_rights_op(op) {
        let (role, cube, sl) = rights_key(op);
        return vec!["rights".into(), role, cube, sl.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join(";")];
    }
    if op["op"] == "add_cube_dimension" || op["op"] == "remove_cube_dimension" {
        return vec!["cube_dimension".into(), normalise(&s(&op["cube"])), normalise(&s(&op["dimension"]))];
    }
    if op["op"] == "delete_cube" || op["op"] == "restore_cube" {
        return vec!["cube".into(), normalise(&s(&op["cube"]))];
    }
    if op["op"] == "save_link" || op["op"] == "delete_link" {
        return vec!["link".into(), normalise(&s(&op["link"]))];
    }
    if op["op"] == "delete_attribute" || op["op"] == "restore_attribute" {
        return vec!["attribute".into(), normalise(&s(&op["dimension"])), normalise(&s(&op["attribute"]))];
    }
    if op["op"] == "delete_dimension" || op["op"] == "restore_dimension" {
        return vec!["dimension".into(), normalise(&s(&op["dimension"]))];
    }
    if op["op"] == "delete_element" || op["op"] == "restore_element" {
        return vec!["element".into(), normalise(&s(&op["dimension"])), normalise(&s(&op["element"]))];
    }
    if op["op"] == "move_element" {
        return vec!["move".into(), normalise(&s(&op["dimension"])), normalise(&s(&op["element"]))];
    }
    if op["op"] == "rename" || op["op"] == "relink" {
        return vec![s(&op["op"]), normalise(&s(&op["link"])), s(&op["kind"]), normalise(&s(&op["dimension"])), normalise(&s(&op["from"])), normalise(&s(&op["to"]))];
    }
    let t = &op["target"];
    let mut k = vec!["metadata".into(), target_kind(t).into()];
    for f in ["dimension", "element", "attribute", "cube"] {
        if let Some(v) = t.get(f) {
            k.push(normalise(&crate::compile::py_str_pub(v)));
        }
    }
    k
}

/// The thing an operation changes, as diff_sandbox, refresh and revert name it.
/// What an operation takes away by name: the object it renames or deletes, as (kind, dimension,
/// name) normalised, its label, and what it did to it (Dec 5, docs/cube-restructure.md B1).
pub(crate) fn removed_object(op: &Value) -> Option<((String, String, String), String, String)> {
    let s = |k: &str| op[k].as_str().unwrap_or_default().to_string();
    let (kind, dim, name, did) = match op["op"].as_str().unwrap_or_default() {
        "rename" => {
            let kind = s("kind");
            let dim = if kind == "element" || kind == "attribute" { s("dimension") } else { String::new() };
            (kind, dim, s("from"), format!("renamed it to '{}'", s("to")))
        }
        "delete_element" => ("element".into(), s("dimension"), s("element"), "deleted it".into()),
        "delete_attribute" => ("attribute".into(), s("dimension"), s("attribute"), "deleted it".into()),
        "delete_dimension" => ("dimension".into(), String::new(), s("dimension"), "deleted it".into()),
        "delete_cube" => ("cube".into(), String::new(), s("cube"), "deleted it".into()),
        _ => return None,
    };
    let label = match kind.as_str() {
        "element" => format!("Element '{name}' of '{dim}'"),
        "attribute" => format!("Attribute '{name}' of '{dim}'"),
        "dimension" => format!("Dimension '{name}'"),
        _ => format!("Cube '{name}'"),
    };
    Some(((kind, normalise(&dim), normalise(&name)), label, did))
}

impl<K: Key> Api<K> {
    /// A sandbox renaming or deleting an object the base renamed or deleted since it opened: the
    /// sandbox's change cannot apply, and was silently lost (Dec 5: two sandboxes renamed one
    /// element, both commits said done, the second rename was gone). Refused, each clash listed.
    pub(crate) fn structure_clashes(&self, si: usize) -> Res<()> {
        let mut gone: HashMap<(String, String, String), (u64, String)> = HashMap::new();
        for h in self.structure_since(self.sandboxes[si].base_version) {
            if let Some((key, _, did)) = removed_object(h) {
                gone.entry(key).or_insert((h["version"].as_u64().unwrap_or(0), did));
            }
        }
        if gone.is_empty() {
            return Ok(());
        }
        let clashes: Vec<String> = self.sandboxes[si].structure.iter().filter_map(|op| {
            let (key, label, mine) = removed_object(op)?;
            let (v, did) = gone.get(&key)?;
            Some(format!("{label}: this sandbox {mine}, but version {v} {did}."))
        }).collect();
        if clashes.is_empty() {
            return Ok(());
        }
        let n = clashes.len();
        Err(structure_err(format!("{n} of this sandbox's changes clash with changes committed since it opened.", ),
                          clashes, "Take them back with undo_structure (it undoes the latest changes), refresh, and make them again under the current names (describe_model shows them); or discard the sandbox."))
    }
}

/// api.py _touches: whether committed operation `x` changes an object (kind, dimension, name),
/// and the object's dimension and name after it (renames are followed). A rename of the object,
/// or of something inside a dimension, changes it; a rename of the dimension holding it does not.
fn touches(x: &Value, kind: &str, dim: Option<String>, name: String) -> (bool, Option<String>, String) {
    let same = |a: &Value, b: &str| a.as_str().is_some_and(|a| normalise(a) == normalise(b));
    let same_dim = |a: &Value| dim.as_deref().is_some_and(|d| same(a, d));
    let op = x["op"].as_str().unwrap_or_default();
    let t = &x["target"];
    if op == "rename" {
        if x["kind"] == kind && same(&x["from"], &name) && (kind == "cube" || kind == "dimension" || same_dim(&x["dimension"])) {
            let to = x["to"].as_str().unwrap_or_default().to_string();
            return (true, dim, to);
        }
        if (kind == "element" || kind == "attribute") && x["kind"] == "dimension" && same_dim(&x["from"]) {
            return (false, x["to"].as_str().map(str::to_string), name);
        }
        let hit = kind == "dimension" && (x["kind"] == "element" || x["kind"] == "attribute") && same(&x["dimension"], &name);
        return (hit, dim, name);
    }
    if op == "relink" {
        return (false, dim, name);
    }
    let hit = match kind {
        "cube" => same(&x["cube"], &name) || same(&t["cube"], &name),
        "dimension" => same(&x["dimension"], &name) || same(&t["dimension"], &name),
        _ if !(same_dim(&x["dimension"]) || same_dim(&t["dimension"])) => false,
        "attribute" => same(&x["attribute"], &name) || same(&t["attribute"], &name),
        _ => {
            let mut named = vec![&x["element"], &t["element"], &x["under"], &x["move_to"]];
            if op == "move_element" {
                named.extend([&x["from"], &x["to"]]);
            }
            named.iter().any(|n| same(n, &name)) || (op == "add_elements" && added_names(x).iter().any(|n| normalise(n) == normalise(&name)))
        }
    };
    (hit, dim, name)
}

pub(crate) fn op_label(op: &Value) -> Value {
    match op["op"].as_str().unwrap_or_default() {
        "add_dimension" => return json!({"dimension": op["dimension"]}),
        "add_elements" => return json!({"dimension": op["dimension"], "elements": added_names(op)}),
        "add_attribute" => return json!({"dimension": op["dimension"], "attribute": op["attribute"]}),
        "add_cube" => return json!({"cube": op["cube"]}),
        _ => {}
    }
    if is_subset_op(op) {
        return json!({"dimension": op["dimension"], "subset": op["subset"]});
    }
    if is_rule_op(op) {
        return json!({"cube": op["cube"], "rule": op["rule"]});
    }
    if is_rights_op(op) {
        let mut m = Map::new();
        m.insert("cube".into(), op["cube"].clone());
        m.insert("rights".into(), op["role"].clone());
        if op["slice"].as_object().is_some_and(|x| !x.is_empty()) {
            m.insert("slice".into(), op["slice"].clone());
        }
        if op["op"] == "save_rights" {
            m.insert("rule".into(), op["rule"].clone());
        } else {
            m.insert("deleted".into(), json!(true));
        }
        return Value::Object(m);
    }
    if is_grant_op(op) {
        let mut m = Map::new();
        m.insert("dimension".into(), op["dimension"].clone());
        m.insert("grant".into(), op["role"].clone());
        put_grant_on(&mut m, op);
        if op["op"] == "save_grant" {
            m.insert("right".into(), op["right"].clone());
        } else {
            m.insert("deleted".into(), json!(true));
        }
        return Value::Object(m);
    }
    if op["op"] == "add_cube_dimension" {
        return json!({"cube": op["cube"], "add": op["dimension"], "at": op["at"]});
    }
    if op["op"] == "remove_cube_dimension" {
        return json!({"cube": op["cube"], "remove": op["dimension"], "keep": op["keep"]});
    }
    if op["op"] == "relink" {
        let mut m = Map::new();
        m.insert("link".into(), op["link"].clone());
        m.insert("follows".into(), op["kind"].clone());
        if op["dimension"].as_str().is_some_and(|d| !d.is_empty()) {
            m.insert("dimension".into(), op["dimension"].clone());
        }
        m.insert("from".into(), op["from"].clone());
        m.insert("to".into(), op["to"].clone());
        return Value::Object(m);
    }
    if op["op"] == "save_link" || op["op"] == "delete_link" {
        let mut m = Map::new();
        m.insert("link".into(), op["link"].clone());
        if op["op"] == "delete_link" {
            m.insert("deleted".into(), json!(true));
        }
        return Value::Object(m);
    }
    if op["op"] == "delete_attribute" || op["op"] == "restore_attribute" {
        let mut m = Map::new();
        m.insert(if op["op"] == "delete_attribute" { "delete" } else { "restore" }.into(), op["attribute"].clone());
        m.insert("what".into(), json!("attribute"));
        m.insert("dimension".into(), op["dimension"].clone());
        return Value::Object(m);
    }
    if op["op"] == "delete_dimension" || op["op"] == "restore_dimension" {
        let mut m = Map::new();
        m.insert(if op["op"] == "delete_dimension" { "delete" } else { "restore" }.into(), op["dimension"].clone());
        m.insert("what".into(), json!("dimension"));
        return Value::Object(m);
    }
    if op["op"] == "delete_cube" || op["op"] == "restore_cube" {
        let mut m = Map::new();
        m.insert(if op["op"] == "delete_cube" { "delete" } else { "restore" }.into(), op["cube"].clone());
        m.insert("what".into(), json!("cube"));
        return Value::Object(m);
    }
    if op["op"] == "delete_element" || op["op"] == "restore_element" {
        let mut m = Map::new();
        m.insert(if op["op"] == "delete_element" { "delete" } else { "restore" }.into(), op["element"].clone());
        m.insert("dimension".into(), op["dimension"].clone());
        return Value::Object(m);
    }
    if op["op"] == "move_element" {
        let mut m = Map::new();
        m.insert("move".into(), op["element"].clone());
        m.insert("dimension".into(), op["dimension"].clone());
        m.insert("from".into(), op["from"].clone());
        m.insert("to".into(), op["to"].clone());
        if !op["weight"].is_null() {
            m.insert("weight".into(), op["weight"].clone());
        }
        return Value::Object(m);
    }
    if op["op"] == "rename" {
        let mut m = Map::new();
        m.insert("rename".into(), op["kind"].clone());
        if op["dimension"].as_str().is_some_and(|d| !d.is_empty()) {
            m.insert("dimension".into(), op["dimension"].clone());
        }
        m.insert("from".into(), op["from"].clone());
        m.insert("to".into(), op["to"].clone());
        return Value::Object(m);
    }
    let mut m = Map::new();
    m.insert("metadata".into(), json!(target_kind(&op["target"])));
    for (k, v) in op["target"].as_object().into_iter().flatten() {
        m.insert(k.clone(), v.clone());
    }
    Value::Object(m)
}

/// What an operation sets: a subset's or rule's definition, or the labels set.
pub(crate) fn op_definition(op: &Value) -> Value {
    if op["op"] == "set_metadata" { op.get("set").cloned() } else { op.get("definition").cloned() }.unwrap_or(Value::Null)
}

fn named<'a>(items: &'a mut Value, name: &Value) -> &'a mut Value {
    let key = normalise(&crate::compile::py_str_pub(name));
    items.as_array_mut().and_then(|a| a.iter_mut().find(|x| normalise(x["name"].as_str().unwrap_or_default()) == key)).expect("checked before")
}

fn rule_at(rules: &[Value], name: &str) -> Option<usize> {
    rules.iter().position(|r| normalise(&rule_name(r).unwrap_or_default()) == normalise(name))
}

/// structure.py _element_meta: an element's metadata object in a dimension (created if missing).
fn element_meta<'a>(dim: &'a mut Value, name: &str) -> &'a mut Value {
    let obj = dim.as_object_mut().unwrap();
    let elements = obj.entry("elements").or_insert_with(|| json!({}));
    if let Value::Array(list) = elements {
        *elements = Value::Object(list.iter().map(|e| (crate::compile::py_str_pub(e), json!({}))).collect());
    } else if !elements.is_object() {
        *elements = json!({});
    }
    let elements = elements.as_object_mut().unwrap();
    let key = elements.keys().find(|k| normalise(k) == normalise(name)).cloned().unwrap_or_else(|| name.to_string());
    let meta = elements.entry(key).or_insert_with(|| json!({}));
    if meta.is_null() {
        *meta = json!({});
    }
    meta
}

/// A line's weight prefix as a consolidation takes it: -1, 0, 1, or the weight's text.
fn weight_of(line: &str) -> Value {
    let text = line.trim();
    match text.chars().next() {
        Some('-') => json!(-1),
        Some('~') => json!(0),
        Some('+') => json!(1),
        Some('*') => json!(text[1..].split_once(' ').map_or(&text[1..], |(w, _)| w)),
        _ => json!(1),
    }
}

/// Outline lines relative to a parent, as consolidation pairs: the parent's new children, and
/// the children of each new total among them (in first-seen order).
fn consolidations_of(lines: &[String]) -> (Vec<Value>, Vec<(String, Vec<Value>)>) {
    let mut top = Vec::new();
    let mut nested: Vec<(String, Vec<Value>)> = Vec::new();
    let mut stack: Vec<(usize, String)> = Vec::new();
    for line in lines.iter().filter(|l| !is_blank(l)) {
        let (depth, name) = (outline_depth(line), outline_name(line));
        while stack.last().is_some_and(|s| s.0 >= depth) {
            stack.pop();
        }
        let pair = json!([name, weight_of(line)]);
        match stack.last() {
            Some((_, parent)) => match nested.iter_mut().find(|(p, _)| p == parent) {
                Some((_, kids)) => kids.push(pair),
                None => nested.push((parent.clone(), vec![pair])),
            },
            None => top.push(pair),
        }
        stack.push((depth, name));
    }
    (top, nested)
}

/// structure.py _insert_under: outline lines (relative: indent 0 is a child) under a total,
/// wherever the document lists its children; else in its consolidations.
fn insert_under(dim: &mut Value, under: &str, lines: &[String], after: Option<&str>) {
    let lines: Vec<String> = lines.iter().filter(|l| !is_blank(l)).cloned().collect();
    let mut done = false;
    if let Some(hierarchies) = dim.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
        for outline in hierarchies.values_mut() {
            let Some(outline) = outline.as_array_mut() else { continue };
            let text = |v: &Value| v.as_str().unwrap_or_default().to_string();
            let mut i = 0;
            while i < outline.len() {
                let line = text(&outline[i]);
                if is_blank(&line) || normalise(&outline_name(&line)) != normalise(under) {
                    i += 1;
                    continue;
                }
                let d = outline_depth(&line);
                let mut end = i + 1;
                while end < outline.len() && (is_blank(&text(&outline[end])) || outline_depth(&text(&outline[end])) > d) {
                    end += 1;
                }
                if end == i + 1 {
                    i += 1;
                    continue;
                }
                let mut at = end;
                if let Some(after) = after {
                    for j in i + 1..end {
                        let lj = text(&outline[j]);
                        if !is_blank(&lj) && outline_depth(&lj) == d + 1 && normalise(&outline_name(&lj)) == normalise(after) {
                            at = j + 1;
                            while at < end && (is_blank(&text(&outline[at])) || outline_depth(&text(&outline[at])) > d + 1) {
                                at += 1;
                            }
                            break;
                        }
                    }
                }
                let indent = " ".repeat(2 * (d + 1));
                outline.splice(at..at, lines.iter().map(|l| json!(format!("{indent}{l}"))));
                done = true;
                i = end + lines.len();
            }
        }
    }
    if done {
        return;
    }
    into_consolidations(dim, under, &lines, after);
}

/// insert_under for a total no outline lists children of: its children go in consolidations.
fn into_consolidations(dim: &mut Value, under: &str, lines: &[String], after: Option<&str>) {
    let (top, nested) = consolidations_of(lines);
    let obj = dim.as_object_mut().unwrap();
    if !obj.get("consolidations").is_some_and(|c| c.is_object()) {
        obj.insert("consolidations".into(), json!({}));
    }
    let cons = obj["consolidations"].as_object_mut().unwrap();
    let key = cons.keys().find(|k| normalise(k) == normalise(under)).cloned().unwrap_or_else(|| under.to_string());
    let after_key = after.map(normalise);
    match cons.get(&key).cloned() {
        Some(Value::Object(children)) => {
            let mut items: Vec<(String, Value)> = children.into_iter().collect();
            let at = items.iter().position(|(c, _)| after_key.as_deref() == Some(&normalise(c))).map_or(items.len(), |i| i + 1);
            items.splice(at..at, top.iter().map(|pair| (pair[0].as_str().unwrap().to_string(), pair[1].clone())));
            cons.insert(key, Value::Object(items.into_iter().collect()));
        }
        other => {
            let mut children: Vec<Value> = match other {
                Some(Value::Array(a)) => a,
                _ => Vec::new(),
            };
            let name_of = |c: &Value| match c {
                Value::String(s) => s.clone(),
                Value::Array(a) => a.first().map(crate::compile::py_str_pub).unwrap_or_default(),
                other => crate::compile::py_str_pub(other),
            };
            let at = children.iter().position(|c| after_key.as_deref() == Some(&normalise(&name_of(c)))).map_or(children.len(), |i| i + 1);
            children.splice(at..at, top);
            cons.insert(key, Value::Array(children));
        }
    }
    for (parent, kids) in nested {
        cons.insert(parent, Value::Array(kids));
    }
}

fn add_to_document(doc: &mut Value, op: &Value) {
    let kind = op["op"].as_str().unwrap_or_default();
    let push = |doc: &mut Value, key: &str, v: Value| {
        let obj = doc.as_object_mut().unwrap();
        if !obj.get(key).is_some_and(|x| x.is_array()) {
            obj.insert(key.into(), json!([]));
        }
        obj[key].as_array_mut().unwrap().push(v);
    };
    if kind == "add_dimension" {
        return push(doc, "dimensions", op["definition"].clone());
    }
    if kind == "add_cube" {
        return push(doc, "cubes", op["definition"].clone());
    }
    let dim = named(&mut doc["dimensions"], &op["dimension"]);
    if kind == "add_attribute" {
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("attributes").is_some_and(|a| a.is_object()) {
            obj.insert("attributes".into(), json!({}));
        }
        obj["attributes"].as_object_mut().unwrap().insert(op["attribute"].as_str().unwrap_or_default().to_string(), op["definition"].clone());
        return;
    }
    let lines: Vec<String> = op["elements"].as_array().into_iter().flatten().map(|l| l.as_str().unwrap_or_default().to_string()).collect();
    if let Some(h) = op["hierarchy"].as_str() {
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("hierarchies").is_some_and(|x| x.is_object()) {
            obj.insert("hierarchies".into(), json!({}));
        }
        obj["hierarchies"].as_object_mut().unwrap().insert(h.to_string(), json!(lines));
    } else if let Some(under) = op["under"].as_str() {
        insert_under(dim, under, &lines, op["after"].as_str());
    } else if let Some(list) = dim.get_mut("elements").and_then(|e| e.as_array_mut()) {
        list.extend(lines.iter().filter(|l| !is_blank(l)).map(|l| json!(outline_name(l))));
    } else {
        for l in lines.iter().filter(|l| !is_blank(l)) {
            element_meta(dim, &outline_name(l));
        }
    }
    for (name, meta) in op["metadata"].as_object().into_iter().flatten() {
        let holder = element_meta(dim, name).as_object_mut().unwrap();
        for (k, v) in meta.as_object().into_iter().flatten() {
            holder.insert(k.clone(), v.clone());
        }
    }
}

/// Apply one operation to a model document (in place); returns what it replaced.
pub(crate) fn apply_to_document(doc: &mut Value, op: &Value) -> Value {
    let kind = op["op"].as_str().unwrap_or_default();
    if is_add_op(op) {
        add_to_document(doc, op);
        return Value::Null;
    }
    if kind == "rename" {
        rename(doc, op);
        return Value::Null;
    }
    if kind == "relink" {
        crate::renames::relink_document(doc, op);
        return Value::Null;
    }
    if kind == "add_cube_dimension" {
        return add_cube_dimension(doc, op);
    }
    if kind == "remove_cube_dimension" {
        return remove_cube_dimension(doc, op);
    }
    if kind == "move_element" {
        return move_element(doc, op);
    }
    if kind == "save_link" || kind == "delete_link" {
        let obj = doc.as_object_mut().unwrap();
        if !obj.get("links").is_some_and(|l| l.is_array()) {
            obj.insert("links".into(), json!([]));
        }
        let links = obj["links"].as_array_mut().unwrap();
        let name = op["link"].as_str().unwrap_or_default();
        let at = links.iter().position(|l| l["name"].as_str().is_some_and(|n| normalise(n) == normalise(name)));
        let was = match at {
            Some(i) if links[i]["deleted"] != json!(true) => links[i].clone(),
            _ => Value::Null,
        };
        if kind == "delete_link" {
            if let Some(i) = at {
                links[i]["deleted"] = json!(true);
            }
            return was;
        }
        let mut new = op["definition"].clone();
        if let Some(m) = new.as_object_mut() {
            m.shift_remove("deleted");
        }
        match at {
            Some(i) => links[i] = new, // replaced where it was (a deleted one comes back in its place)
            None => links.push(new),
        }
        return was;
    }
    if kind == "delete_attribute" || kind == "restore_attribute" {
        let dim = named(&mut doc["dimensions"], &op["dimension"]);
        let want = normalise(op["attribute"].as_str().unwrap_or_default());
        if let Some(attrs) = dim.get_mut("attributes").and_then(|a| a.as_object_mut()) {
            if let Some(key) = attrs.keys().find(|k| normalise(k) == want).cloned() {
                if let Some(decl) = attrs.get_mut(&key).and_then(|d| d.as_object_mut()) {
                    if kind == "delete_attribute" {
                        decl.insert("deleted".into(), json!(true));
                    } else {
                        decl.shift_remove("deleted");
                    }
                }
            }
        }
        return Value::Null;
    }
    if kind == "delete_dimension" || kind == "restore_dimension" {
        let dim = named(&mut doc["dimensions"], &op["dimension"]).as_object_mut().unwrap();
        if kind == "delete_dimension" {
            dim.insert("deleted".into(), json!(true));
        } else {
            dim.shift_remove("deleted");
        }
        return Value::Null;
    }
    if kind == "delete_cube" || kind == "restore_cube" {
        let cube = named(&mut doc["cubes"], &op["cube"]).as_object_mut().unwrap();
        if kind == "delete_cube" {
            cube.insert("deleted".into(), json!(true));
        } else {
            cube.shift_remove("deleted");
        }
        return Value::Null;
    }
    if kind == "delete_element" {
        return delete_element(doc, op);
    }
    if kind == "restore_element" {
        restore_element(doc, op);
        return Value::Null;
    }
    if is_rights_op(op) {
        let obj = doc.as_object_mut().unwrap();
        if !obj.get("rights").is_some_and(|g| g.is_array()) {
            obj.insert("rights".into(), json!([]));
        }
        let key = rights_key(op);
        let rights = obj["rights"].as_array_mut().unwrap();
        let at = rights.iter().position(|r| rights_key(r) == key);
        let was = at.map_or(Value::Null, |i| rights[i].clone());
        if kind == "delete_rights" {
            if let Some(i) = at {
                rights.remove(i);
            }
        } else {
            match at {
                Some(i) => rights[i] = rights_entry(op), // replaced where it was
                None => rights.push(rights_entry(op)),
            }
        }
        if rights.is_empty() {
            obj.shift_remove("rights");
        }
        return was;
    }
    if is_grant_op(op) {
        let dim = named(&mut doc["dimensions"], &op["dimension"]);
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("grants").is_some_and(|g| g.is_array()) {
            obj.insert("grants".into(), json!([]));
        }
        let (role, target) = (normalise(&crate::compile::py_str_pub(&op["role"])), grant_target(op));
        let grants = obj["grants"].as_array_mut().unwrap();
        let at = grants.iter().position(|g| grant_target(g) == target
                                            && normalise(&crate::compile::py_str_pub(g.get("role").unwrap_or(&Value::Null))) == role);
        let was = at.map_or(Value::Null, |i| grants[i].clone());
        if kind == "delete_grant" {
            if let Some(i) = at {
                grants.remove(i);
            }
        } else {
            let mut new = Map::new();
            new.insert("role".into(), op["role"].clone());
            put_grant_on(&mut new, op);
            new.insert("right".into(), op["right"].clone());
            match at {
                Some(i) => grants[i] = Value::Object(new), // replaced where it was
                None => grants.push(Value::Object(new)),
            }
        }
        if grants.is_empty() {
            obj.shift_remove("grants");
        }
        return was;
    }
    if is_subset_op(op) {
        let dim = named(&mut doc["dimensions"], &op["dimension"]);
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("subsets").is_some_and(|s| s.is_object()) {
            obj.insert("subsets".into(), json!({}));
        }
        let subsets = obj["subsets"].as_object_mut().unwrap();
        let name = op["subset"].as_str().unwrap_or_default();
        let key = subsets.keys().find(|k| normalise(k) == normalise(name)).cloned();
        let was = key.as_ref().map_or(Value::Null, |k| subsets[k].clone());
        if kind == "delete_subset" {
            if let Some(k) = &key {
                subsets.shift_remove(k);
            }
        } else if let Some(k) = key {
            // Replaced where it was.
            let old = std::mem::take(subsets);
            for (k2, v) in old {
                if k2 == k { subsets.insert(name.to_string(), op["definition"].clone()); } else { subsets.insert(k2, v); }
            }
        } else {
            subsets.insert(name.to_string(), op["definition"].clone());
        }
        if subsets.is_empty() {
            obj.shift_remove("subsets");
        }
        return was;
    }
    if is_rule_op(op) {
        let cube = named(&mut doc["cubes"], &op["cube"]).as_object_mut().unwrap();
        if !cube.get("rules").is_some_and(|r| r.is_array()) {
            cube.insert("rules".into(), json!([]));
        }
        let rules = cube["rules"].as_array_mut().unwrap();
        let i = rule_at(rules, op["rule"].as_str().unwrap_or_default());
        let was = match i {
            None => Value::Null,
            Some(i) => json!({"definition": rules[i], "before": rules.get(i + 1).and_then(rule_name)}),
        };
        if let Some(i) = i {
            rules.remove(i);
        }
        if kind == "save_rule" {
            let mut at = i.unwrap_or(rules.len());
            if let Some(b) = op["before"].as_str() {
                at = rule_at(rules, b).unwrap_or(rules.len());
            }
            rules.insert(at, op["definition"].clone());
        }
        return was;
    }
    let target = &op["target"];
    let holder: &mut Value = match target_kind(target) {
        "model" => doc,
        "cube" => named(&mut doc["cubes"], &target["cube"]),
        kind => {
            let dim = named(&mut doc["dimensions"], &target["dimension"]);
            if kind == "dimension" {
                dim
            } else if kind == "attribute" {
                let want = normalise(target["attribute"].as_str().unwrap_or_default());
                let attrs = dim["attributes"].as_object_mut().expect("the attribute's dimension declares attributes");
                let key = attrs.keys().find(|k| normalise(k) == want).cloned().expect("a declared attribute");
                let a = attrs.get_mut(&key).unwrap();
                if !a.is_object() {
                    *a = json!({});
                }
                a
            } else {
                element_meta(dim, target["element"].as_str().unwrap_or_default())
            }
        }
    };
    let holder = holder.as_object_mut().unwrap();
    let mut was = Map::new();
    for (field, value) in op["set"].as_object().into_iter().flatten() {
        was.insert(field.clone(), holder.get(field).cloned().unwrap_or(Value::Null));
        if value.is_null() {
            holder.shift_remove(field);
        } else {
            holder.insert(field.clone(), value.clone());
        }
    }
    Value::Object(was)
}

fn line_text(v: &Value) -> String {
    v.as_str().unwrap_or_default().to_string()
}

/// The line after outline line i and the lines under it.
fn subtree_end(outline: &[Value], i: usize) -> usize {
    let d = outline_depth(&line_text(&outline[i]));
    let mut end = i + 1;
    while end < outline.len() && (is_blank(&line_text(&outline[end])) || outline_depth(&line_text(&outline[end])) > d) {
        end += 1;
    }
    end
}

/// The line of child `name` among the children outline line i lists (lines i+1 to end).
fn child_line(outline: &[Value], i: usize, end: usize, name: &str) -> Option<usize> {
    let d = outline_depth(&line_text(&outline[i]));
    (i + 1..end).find(|&j| {
        let l = line_text(&outline[j]);
        !is_blank(&l) && outline_depth(&l) == d + 1 && normalise(&outline_name(&l)) == normalise(name)
    })
}

fn cons_name(c: &Value) -> String {
    match c {
        Value::String(s) => s.clone(),
        Value::Array(a) => a.first().map(crate::compile::py_str_pub).unwrap_or_default(),
        other => crate::compile::py_str_pub(other),
    }
}

fn is_one(w: &Value) -> bool {
    w.as_i64() == Some(1) || w.as_f64() == Some(1.0)
}

/// structure.py _detach: take `el` from every listing of `parent`'s children. Whether it was
/// there, its weight and next sibling (from the first listing), and its outline lines
/// (relative) with what is under it, if an outline listed it.
fn detach(dim: &mut Value, parent: &str, el: &str) -> (bool, Value, Value, Option<Vec<String>>) {
    let (mut found, mut weight, mut before, mut block) = (false, Value::Null, Value::Null, None);
    if let Some(hierarchies) = dim.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
        for outline in hierarchies.values_mut() {
            let Some(outline) = outline.as_array_mut() else { continue };
            let mut i = 0;
            while i < outline.len() {
                let line = line_text(&outline[i]);
                if is_blank(&line) || normalise(&outline_name(&line)) != normalise(parent) {
                    i += 1;
                    continue;
                }
                let end = subtree_end(outline, i);
                let Some(j) = child_line(outline, i, end, el) else {
                    i = end.max(i + 1);
                    continue;
                };
                let k = subtree_end(outline, j);
                if !found {
                    found = true;
                    weight = weight_of(&line_text(&outline[j]));
                    let mut n = k;
                    while n < end && is_blank(&line_text(&outline[n])) {
                        n += 1;
                    }
                    before = if n < end { json!(outline_name(&line_text(&outline[n]))) } else { Value::Null };
                    let cut = 2 * outline_depth(&line_text(&outline[j]));
                    block = Some(outline[j..k].iter().map(line_text).filter(|l| !is_blank(l)).map(|l| l[cut.min(l.len())..].to_string()).collect());
                }
                outline.drain(j..k);
                i = end - (k - j);
            }
        }
    }
    if let Some(cons) = dim.get_mut("consolidations").and_then(|c| c.as_object_mut()) {
        if let Some(key) = cons.keys().find(|k| normalise(k) == normalise(parent)).cloned() {
            match cons.get_mut(&key) {
                Some(Value::Object(children)) => {
                    let keys: Vec<String> = children.keys().cloned().collect();
                    if let Some(at) = keys.iter().position(|c| normalise(c) == normalise(el)) {
                        if !found {
                            found = true;
                            weight = children[&keys[at]].clone();
                            before = keys.get(at + 1).map_or(Value::Null, |k| json!(k));
                        }
                        children.shift_remove(&keys[at]);
                    }
                }
                Some(Value::Array(children)) => {
                    if let Some(at) = children.iter().position(|c| normalise(&cons_name(c)) == normalise(el)) {
                        if !found {
                            found = true;
                            weight = match &children[at] {
                                Value::Array(a) => a.get(1).cloned().unwrap_or(json!(1)),
                                _ => json!(1),
                            };
                            before = children.get(at + 1).map_or(Value::Null, |c| json!(cons_name(c)));
                        }
                        children.remove(at);
                    }
                }
                _ => {}
            }
        }
    }
    (found, weight, before, block)
}

/// structure.py _attach: put `el` under `parent` (before sibling `before`, else last) in every
/// listing of `parent`'s children, with the lines under it that `block` brings.
fn attach(dim: &mut Value, parent: &str, el: &str, weight: &Value, before: Option<&str>, block: Option<&[String]>) -> Result<(), String> {
    let head = block.and_then(|b| b.first()).map_or_else(|| el.to_string(), |l| outline_name(l));
    let mut lines = vec![format!("{}{head}", weight_prefix(weight))];
    lines.extend(block.map(|b| b[1..].to_vec()).unwrap_or_default());
    let (mut in_outline, mut listed) = (false, false);
    if let Some(hierarchies) = dim.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
        for outline in hierarchies.values_mut() {
            let Some(outline) = outline.as_array_mut() else { continue };
            let mut i = 0;
            while i < outline.len() {
                let line = line_text(&outline[i]);
                if is_blank(&line) || normalise(&outline_name(&line)) != normalise(parent) {
                    i += 1;
                    continue;
                }
                let end = subtree_end(outline, i);
                if end == i + 1 {
                    i += 1;
                    continue;
                }
                let at = before.and_then(|b| child_line(outline, i, end, b)).unwrap_or(end);
                let indent = "  ".repeat(outline_depth(&line) + 1);
                outline.splice(at..at, lines.iter().map(|l| json!(format!("{indent}{l}"))));
                in_outline = true;
                listed = true;
                i = end + lines.len();
            }
        }
    }
    if let Some(cons) = dim.get_mut("consolidations").and_then(|c| c.as_object_mut()) {
        if let Some(key) = cons.keys().find(|k| normalise(k) == normalise(parent)).cloned() {
            let is_before = |n: &str| before.is_some_and(|b| normalise(b) == normalise(n));
            match cons.get_mut(&key) {
                Some(Value::Object(children)) => {
                    let at = children.keys().position(|c| is_before(c)).unwrap_or(children.len());
                    children.shift_insert(at, head.clone(), weight.clone());
                    listed = true;
                }
                Some(Value::Array(children)) => {
                    let at = children.iter().position(|c| is_before(&cons_name(c))).unwrap_or(children.len());
                    children.insert(at, if is_one(weight) { json!(head) } else { json!([head, weight]) });
                    listed = true;
                }
                _ => {}
            }
        }
    }
    if !listed {
        // 8b: a total that became a leaf (its last child deleted) gets it back
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("consolidations").is_some_and(|c| c.is_object()) {
            obj.insert("consolidations".into(), json!({}));
        }
        obj["consolidations"].as_object_mut().unwrap().insert(parent.to_string(), json!([if is_one(weight) { json!(head) } else { json!([head, weight]) }]));
        in_outline = false;
    }
    if !in_outline {
        keep_children(dim, block);
    }
    Ok(())
}

/// structure.py _keep_children: what outline lines `block` put under its elements, kept as
/// consolidations where the document lists those children nowhere else.
fn keep_children(dim: &mut Value, block: Option<&[String]>) {
    let Some(block) = block.filter(|b| b.len() > 1) else { return };
    let (_, nested) = consolidations_of(block);
    let obj = dim.as_object_mut().unwrap();
    if !obj.get("consolidations").is_some_and(|c| c.is_object()) {
        obj.insert("consolidations".into(), json!({}));
    }
    let cons = obj["consolidations"].as_object_mut().unwrap();
    for (parent, kids) in nested {
        if !cons.keys().any(|k| normalise(k) == normalise(&parent)) {
            cons.insert(parent, Value::Array(kids));
        }
    }
}

/// structure.py _reweight: move_element with from = to: the element's weight (null keeps it)
/// and, with `before` (or `last`, which only an undo sets), its place, changed where each
/// listing of `parent`'s children has it.
fn reweight(dim: &mut Value, parent: &str, el: &str, weight: &Value, before: Option<&str>, last: bool) -> Value {
    let mut was = Value::Null;
    if let Some(hierarchies) = dim.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
        for outline in hierarchies.values_mut() {
            let Some(outline) = outline.as_array_mut() else { continue };
            let mut i = 0;
            while i < outline.len() {
                let line = line_text(&outline[i]);
                if is_blank(&line) || normalise(&outline_name(&line)) != normalise(parent) {
                    i += 1;
                    continue;
                }
                let mut end = subtree_end(outline, i);
                let Some(j) = child_line(outline, i, end, el) else {
                    i = end.max(i + 1);
                    continue;
                };
                let k = subtree_end(outline, j);
                let mut n = k;
                while n < end && is_blank(&line_text(&outline[n])) {
                    n += 1;
                }
                let lj = line_text(&outline[j]);
                if was.is_null() {
                    was = json!({"weight": weight_of(&lj), "before": if n < end { json!(outline_name(&line_text(&outline[n]))) } else { Value::Null }});
                }
                let w = if weight.is_null() { weight_of(&lj) } else { weight.clone() };
                let mut block = vec![json!(format!("{}{}{}", "  ".repeat(outline_depth(&lj)), weight_prefix(&w), outline_name(&lj)))];
                block.extend(outline[j + 1..k].iter().cloned());
                outline.drain(j..k);
                end -= k - j;
                let at = if last { end } else { before.and_then(|b| child_line(outline, i, end, b)).unwrap_or(j) };
                let len = block.len();
                outline.splice(at..at, block);
                i = end + len;
            }
        }
    }
    if let Some(cons) = dim.get_mut("consolidations").and_then(|c| c.as_object_mut()) {
        if let Some(key) = cons.keys().find(|k| normalise(k) == normalise(parent)).cloned() {
            let is_before = |n: &str| before.is_some_and(|b| normalise(b) == normalise(n));
            match cons.get_mut(&key) {
                Some(Value::Object(children)) => {
                    let mut items: Vec<(String, Value)> = std::mem::take(children).into_iter().collect();
                    if let Some(at) = items.iter().position(|(c, _)| normalise(c) == normalise(el)) {
                        let (name, old) = items.remove(at);
                        if was.is_null() {
                            was = json!({"weight": old, "before": items.get(at).map_or(Value::Null, |(k, _)| json!(k))});
                        }
                        let w = if weight.is_null() { old } else { weight.clone() };
                        let to = if last { items.len() } else { items.iter().position(|(c, _)| is_before(c)).unwrap_or(at) };
                        items.insert(to, (name, w));
                    }
                    *children = items.into_iter().collect();
                }
                Some(Value::Array(children)) => {
                    if let Some(at) = children.iter().position(|c| normalise(&cons_name(c)) == normalise(el)) {
                        let c = children.remove(at);
                        let (name, old) = match &c {
                            Value::Array(a) => (cons_name(&c), a.get(1).cloned().unwrap_or(json!(1))),
                            _ => (cons_name(&c), json!(1)),
                        };
                        if was.is_null() {
                            was = json!({"weight": old, "before": children.get(at).map_or(Value::Null, |c| json!(cons_name(c)))});
                        }
                        let w = if weight.is_null() { old } else { weight.clone() };
                        let to = if last { children.len() } else { children.iter().position(|c| is_before(&cons_name(c))).unwrap_or(at) };
                        children.insert(to, if is_one(&w) { json!(name) } else { json!([name, w]) });
                    }
                }
                _ => {}
            }
        }
    }
    was
}

/// structure.py _parents_in: the parents the document lists `el` under, in its order.
fn parents_in(dim: &Value, el: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut add = |n: &str| {
        if !out.iter().any(|x| normalise(x) == normalise(n)) {
            out.push(n.to_string());
        }
    };
    for outline in dim["hierarchies"].as_object().into_iter().flat_map(|h| h.values()) {
        let mut stack: Vec<(usize, String)> = Vec::new();
        for line in outline.as_array().into_iter().flatten().map(line_text) {
            if is_blank(&line) {
                continue;
            }
            let (d, name) = (outline_depth(&line), outline_name(&line));
            while stack.last().is_some_and(|s| s.0 >= d) {
                stack.pop();
            }
            if let Some((_, p)) = stack.last() {
                if normalise(&name) == normalise(el) {
                    add(p);
                }
            }
            stack.push((d, name));
        }
    }
    for (parent, children) in dim["consolidations"].as_object().into_iter().flatten() {
        let named = match children {
            Value::Object(m) => m.keys().any(|c| normalise(c) == normalise(el)),
            Value::Array(a) => a.iter().any(|c| normalise(&cons_name(c)) == normalise(el)),
            _ => false,
        };
        if named {
            add(parent);
        }
    }
    out
}

/// structure.py _ensure_listed: `name` in the dimension's element list (or metadata).
fn ensure_listed(dim: &mut Value, name: &str) {
    match dim.get_mut("elements") {
        Some(Value::Array(list)) => {
            if !list.iter().any(|e| e.as_str().is_some_and(|e| normalise(e) == normalise(name))) {
                list.push(json!(name));
            }
        }
        _ => {
            element_meta(dim, name);
        }
    }
}

/// structure.py _delete: delete_element on the document (8b). Returns its parents, children
/// and metadata.
fn delete_element(doc: &mut Value, op: &Value) -> Value {
    let dim = named(&mut doc["dimensions"], &op["dimension"]);
    let el = op["element"].as_str().unwrap_or_default().to_string();
    let mut parents = Vec::new();
    let mut block: Option<Vec<String>> = None;
    let mut tops = Vec::new();
    if let Some(hierarchies) = dim.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
        let names: Vec<String> = hierarchies.keys().cloned().collect();
        for (i, h) in names.iter().enumerate() {
            // a hierarchy it tops goes with it
            let lines: Vec<String> = hierarchies[h].as_array().into_iter().flatten().map(line_text).filter(|l| !is_blank(l)).collect();
            if lines.first().is_some_and(|l| outline_depth(l) == 0 && normalise(&outline_name(l)) == normalise(&el)) {
                tops.push(json!([h, i]));
                if block.is_none() {
                    block = Some(lines);
                }
                hierarchies.shift_remove(h);
            }
        }
        if hierarchies.is_empty() {
            dim.as_object_mut().unwrap().shift_remove("hierarchies");
        }
    }
    for p in parents_in(dim, &el) {
        let (_, weight, before, b) = detach(dim, &p, &el);
        parents.push(json!([p, weight, before]));
        if block.is_none() {
            block = b;
        }
    }
    let mut children: Value = Value::Null;
    if let Some(block) = block.filter(|b| b.len() > 1) {
        let (_, nested) = consolidations_of(&block);
        let name = outline_name(&block[0]);
        if let Some((_, kids)) = nested.iter().find(|(p, _)| *p == name) {
            children = json!(kids);
        }
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("consolidations").is_some_and(|c| c.is_object()) {
            obj.insert("consolidations".into(), json!({}));
        }
        let cons = obj["consolidations"].as_object_mut().unwrap();
        for (parent, kids) in nested {
            if normalise(&parent) != normalise(&name) && !cons.keys().any(|k| normalise(k) == normalise(&parent)) {
                cons.insert(parent, Value::Array(kids));
            }
        }
    }
    if let Some(cons) = dim.get_mut("consolidations").and_then(|c| c.as_object_mut()) {
        if let Some(key) = cons.keys().find(|k| normalise(k) == normalise(&el)).cloned() {
            let listed = cons.shift_remove(&key).unwrap_or(Value::Null);
            if children.is_null() {
                children = json!(match listed {
                    Value::Object(m) => m.into_iter().map(|(c, w)| json!([c, w])).collect::<Vec<_>>(),
                    Value::Array(a) => a.into_iter().map(|c| match c {
                        Value::Array(x) => Value::Array(x),
                        other => json!([cons_name(&other), 1]),
                    }).collect(),
                    _ => Vec::new(),
                });
            }
            if cons.is_empty() {
                dim.as_object_mut().unwrap().shift_remove("consolidations");
            }
        }
    }
    let kids: Vec<String> = children.as_array().into_iter().flatten().map(|c| crate::compile::py_str_pub(&c[0])).collect();
    for c in kids {
        ensure_listed(dim, &c); // its children stay, standalone if nowhere else
    }
    let mut metadata = Value::Null;
    match dim.get_mut("elements") {
        Some(Value::Object(m)) => {
            if let Some(key) = m.keys().find(|k| normalise(k) == normalise(&el)).cloned() {
                let v = m.shift_remove(&key).unwrap_or(Value::Null);
                metadata = if v.is_null() { json!({}) } else { v };
            }
        }
        Some(Value::Array(list)) => list.retain(|e| !e.as_str().is_some_and(|e| normalise(e) == normalise(&el))),
        _ => {}
    }
    let obj = dim.as_object_mut().unwrap();
    if !obj.get("deleted_elements").is_some_and(|d| d.is_array()) {
        obj.insert("deleted_elements".into(), json!([]));
    }
    obj["deleted_elements"].as_array_mut().unwrap().push(json!(el));
    // security step 1a: its grants go with it (a later element of its name must not take them)
    let names_it = |g: &Value| g.get("element").is_some_and(|e| normalise(&crate::compile::py_str_pub(e)) == normalise(&el));
    let mut gone = Vec::new();
    if let Some(list) = obj.get_mut("grants").and_then(|g| g.as_array_mut()) {
        gone = list.iter().filter(|g| names_it(g)).cloned().collect();
        list.retain(|g| !names_it(g));
        if list.is_empty() {
            obj.shift_remove("grants");
        }
    }
    let mut was = json!({"parents": parents, "children": children, "metadata": metadata});
    if !tops.is_empty() {
        was["hierarchies"] = json!(tops);
    }
    if !gone.is_empty() {
        was["grants"] = json!(gone);
    }
    was
}

/// structure.py _restore: restore_element, the undo of a delete (8b).
fn restore_element(doc: &mut Value, op: &Value) {
    let dim = named(&mut doc["dimensions"], &op["dimension"]);
    let el = op["element"].as_str().unwrap_or_default().to_string();
    let obj = dim.as_object_mut().unwrap();
    if let Some(list) = obj.get_mut("deleted_elements").and_then(|d| d.as_array_mut()) {
        list.retain(|n| !n.as_str().is_some_and(|n| normalise(n) == normalise(&el)));
        if list.is_empty() {
            obj.shift_remove("deleted_elements");
        }
    }
    let empty = |v: &Value| v.as_array().is_none_or(|a| a.is_empty());
    if let Some(meta) = op.get("metadata").filter(|m| !m.is_null()) {
        let holder = element_meta(dim, &el).as_object_mut().unwrap();
        for (k, v) in meta.as_object().into_iter().flatten() {
            holder.insert(k.clone(), v.clone());
        }
    } else if empty(&op["parents"]) && empty(&op["children"]) {
        ensure_listed(dim, &el);
    }
    if let Some(children) = op["children"].as_array().filter(|c| !c.is_empty()) {
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("consolidations").is_some_and(|c| c.is_object()) {
            obj.insert("consolidations".into(), json!({}));
        }
        let listed: Vec<Value> = children.iter().map(|c| if is_one(&c[1]) { c[0].clone() } else { c.clone() }).collect();
        obj["consolidations"].as_object_mut().unwrap().insert(el.clone(), Value::Array(listed));
    }
    for t in op["hierarchies"].as_array().cloned().unwrap_or_default() {
        // back at its place: the first hierarchy is the dimension's default
        let obj = dim.as_object_mut().unwrap();
        let mut items: Vec<(String, Value)> = obj.get("hierarchies").and_then(|h| h.as_object()).map(|m| m.clone().into_iter().collect()).unwrap_or_default();
        let at = (t[1].as_u64().unwrap_or(0) as usize).min(items.len());
        items.insert(at, (crate::compile::py_str_pub(&t[0]), json!([el])));
        obj.insert("hierarchies".into(), Value::Object(items.into_iter().collect()));
    }
    for p in op["parents"].as_array().cloned().unwrap_or_default() {
        let _ = attach(dim, p[0].as_str().unwrap_or_default(), &el, &p[1], p[2].as_str(), None);
    }
    for g in op["grants"].as_array().cloned().unwrap_or_default() {
        // its grants back, unless one was given since for the same role
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("grants").is_some_and(|g| g.is_array()) {
            obj.insert("grants".into(), json!([]));
        }
        let have = obj["grants"].as_array_mut().unwrap();
        let role = normalise(&crate::compile::py_str_pub(&g["role"]));
        if !have.iter().any(|x| x.get("element").is_some_and(|e| normalise(&crate::compile::py_str_pub(e)) == normalise(&el))
                             && normalise(&crate::compile::py_str_pub(x.get("role").unwrap_or(&Value::Null))) == role) {
            have.push(g);
        }
    }
}

/// structure.py _move: move_element on the document (8b). Returns the weight and next sibling
/// the element had under from.
fn move_element(doc: &mut Value, op: &Value) -> Value {
    let dim = named(&mut doc["dimensions"], &op["dimension"]);
    let el = op["element"].as_str().unwrap_or_default();
    let (frm, to) = (op["from"].as_str(), op["to"].as_str());
    if let (Some(f), Some(t)) = (frm, to) {
        if normalise(f) == normalise(t) {
            let before = op["before"].as_str();
            return reweight(dim, f, el, &op["weight"], before, op["last"].as_bool().unwrap_or(false));
        }
    }
    let (mut was, mut block) = (Value::Null, None);
    if let Some(frm) = frm {
        let (found, weight, before, b) = detach(dim, frm, el);
        if found {
            was = json!({"weight": weight, "before": before});
        }
        block = b;
    }
    if let Some(to) = to {
        let weight = if !op["weight"].is_null() { op["weight"].clone() } else if was.is_null() { json!(1) } else { was["weight"].clone() };
        let _ = attach(dim, to, el, &weight, op["before"].as_str(), block.as_deref()); // checked before
    } else {
        keep_children(dim, block.as_deref());
        match dim.get_mut("elements") {
            Some(Value::Array(list)) => {
                if !list.iter().any(|e| e.as_str().is_some_and(|e| normalise(e) == normalise(el))) {
                    list.push(json!(el));
                }
            }
            _ => {
                element_meta(dim, el);
            }
        }
    }
    was
}

/// Operations that change which elements are under which, beyond what Outlines follows: after
/// one, the dimension (all of them, for a rename) is read from the document again when next asked.
const OUTLINE_RESETS: [&str; 6] = ["delete_element", "restore_element", "rename", "delete_dimension", "restore_dimension", "add_dimension"];

/// A followed dimension: where its children come from, and the changes since (normalised names).
struct Followed<'m> {
    source: Source<'m>,
    added: HashMap<String, HashSet<String>>,
    removed: HashMap<String, HashSet<String>>,
    made: HashSet<String>,
}

enum Source<'m> {
    Base(&'m crate::model::Dim, Ids<'m>),
    Doc(HashMap<String, Vec<String>>),
    None,
}

/// Dec 6 (G4; api.py _Outlines): each dimension's children as a sandbox's operations leave them,
/// step by step: the base model's, then add_elements and move_element applied as changes. After
/// any other operation that changes an outline the dimension is built from the document as the
/// operations so far leave it, once, and followed from there. So a load's thousands of adds and
/// moves cost a constant each, never a rebuild each.
/// Dec 25: a base dimension's element ids by normalised name, as name_index gives them (the first
/// id of each name, deleted elements too): an index made of every name, or, where no two
/// elements share a name (model::Dim::distinct), the base's meta's own index of them (0.3 s
/// saved each time at 1M elements). An id the meta gives is taken only when the element holds
/// that name in the model too (a sandbox's labels can rename it in the meta); a name the meta
/// does not find is looked for in an index made then. NIISA_FULL_NAMES=1 makes the index
/// always; NIISA_CHECK_NAMES=1 makes it too and compares each answer.
enum Ids<'m> {
    Index(HashMap<String, u32>),
    Meta(&'m crate::meta::DimMeta, std::cell::OnceCell<HashMap<String, u32>>, bool),
}

impl<'m> Ids<'m> {
    fn of(dim: &'m crate::model::Dim, meta: Option<&'m crate::meta::Meta>) -> Ids<'m> {
        let dm = meta.and_then(|m| m.dimensions.iter().find(|d| d.name == dim.name))
            .filter(|dm| dim.distinct && dm.elements.len() == dim.names.len() && !std::env::var("NIISA_FULL_NAMES").is_ok_and(|v| v == "1"));
        match dm {
            Some(dm) => Ids::Meta(dm, std::cell::OnceCell::new(), std::env::var("NIISA_CHECK_NAMES").is_ok_and(|v| v == "1")),
            None => Ids::Index(name_index(&dim.names)),
        }
    }

    fn get(&self, key: &str, names: &[String]) -> Option<u32> {
        match self {
            Ids::Index(m) => m.get(key).copied(),
            Ids::Meta(dm, index, check) => {
                let found = dm.find_name(key).filter(|&e| normalise(&dm.elements[e as usize].name) == key).or_else(|| dm.deleted_elements.get(key).copied())
                    .filter(|&e| names.get(e as usize).is_some_and(|n| *n == dm.elements[e as usize].name));
                let index = || index.get_or_init(|| name_index(names)).get(key).copied();
                match found {
                    Some(e) => {
                        if *check {
                            assert_eq!(Some(e), index(), "NIISA_CHECK_NAMES: the meta finds '{key}' at another id than the index");
                        }
                        Some(e)
                    }
                    None => index(),
                }
            }
        }
    }
}

struct Outlines<'m> {
    base: &'m crate::model::Model,
    meta: Option<&'m crate::meta::Meta>,
    base_ok: bool,
    document: Option<&'m Value>,
    ops: &'m [Value],
    doc: Option<Value>,
    upto: usize,
    dims: HashMap<String, Followed<'m>>,
    stale: HashSet<String>,
}

impl<'m> Outlines<'m> {
    fn new(base: &'m crate::model::Model, meta: Option<&'m crate::meta::Meta>, document: Option<&'m Value>, ops: &'m [Value]) -> Self {
        Outlines { base, meta, base_ok: true, document, ops, doc: None, upto: 0, dims: HashMap::new(), stale: HashSet::new() }
    }

    fn followed(&mut self, dn: &str) -> Option<&mut Followed<'m>> {
        if !self.dims.contains_key(dn) {
            if !self.base_ok || self.stale.contains(dn) {
                return None;
            }
            let dim = self.base.dims.iter().find(|d| normalise(&d.name) == dn)?;
            let ix = Ids::of(dim, self.meta);
            self.dims.insert(dn.to_string(), Followed { source: Source::Base(dim, ix), added: HashMap::new(), removed: HashMap::new(), made: HashSet::new() });
        }
        self.dims.get_mut(dn)
    }

    fn is_leaf(&mut self, at: usize, dimension: &str, element: &str) -> bool {
        let dn = normalise(dimension);
        if self.followed(&dn).is_none() {
            let d = self.doc.get_or_insert_with(|| self.document.cloned().unwrap_or(json!({})));
            apply_all(d, &self.ops[self.upto..at]);
            self.upto = at;
            let spec = d["dimensions"].as_array().and_then(|ds| ds.iter().find(|x| normalise(x["name"].as_str().unwrap_or_default()) == dn));
            let source = spec.and_then(crate::compile::outline_children).map_or(Source::None, Source::Doc);
            self.stale.remove(&dn);
            self.dims.insert(dn.clone(), Followed { source, added: HashMap::new(), removed: HashMap::new(), made: HashSet::new() });
        }
        let f = &self.dims[&dn];
        let name = normalise(element);
        if f.added.get(&name).is_some_and(|a| !a.is_empty()) {
            return false; // an earlier operation put a child under it
        }
        let empty = HashSet::new();
        let gone = f.removed.get(&name).unwrap_or(&empty);
        // without copying: every child it had at the source taken away since
        let left = match &f.source {
            Source::Base(dim, ix) => ix.get(&name, &dim.names).map(|e| dim.children[e as usize].iter().any(|&(c, _)| !gone.contains(&normalise(&dim.names[c as usize])))),
            Source::Doc(map) => map.get(&name).map(|k| k.iter().any(|c| !gone.contains(c))),
            Source::None => None,
        };
        match left {
            Some(any) => !any,
            None => f.made.contains(&name),
        }
    }

    fn step(&mut self, op: &Value) {
        let kind = op["op"].as_str().unwrap_or_default();
        let dn = op["dimension"].as_str().map(normalise);
        if kind == "add_elements" || kind == "move_element" {
            let Some(dn) = dn else { return };
            let Some(f) = self.followed(&dn) else { return }; // built from the document when next asked
            let mut child = |parent: Option<&str>, name: &str, on: bool| {
                let c = normalise(name);
                f.made.insert(c.clone());
                if let Some(p) = parent {
                    let p = normalise(p);
                    let (to, from) = if on { (&mut f.added, &mut f.removed) } else { (&mut f.removed, &mut f.added) };
                    to.entry(p.clone()).or_default().insert(c.clone());
                    if let Some(set) = from.get_mut(&p) {
                        set.remove(&c);
                    }
                }
            };
            if kind == "add_elements" {
                let mut stack: Vec<(i64, String)> = op["under"].as_str().map(|u| vec![(-1, u.to_string())]).unwrap_or_default();
                for line in op["elements"].as_array().into_iter().flatten() {
                    let line = line.as_str().unwrap_or_default();
                    let (depth, name) = (outline_depth(line) as i64, outline_name(line));
                    while stack.last().is_some_and(|(d, _)| *d >= depth) {
                        stack.pop();
                    }
                    child(stack.last().map(|(_, p)| p.as_str()), &name, true);
                    stack.push((depth, name));
                }
            } else {
                let (from, to) = (op["from"].as_str(), op["to"].as_str());
                let element = op["element"].as_str().unwrap_or_default();
                if let Some(fr) = from {
                    if to.is_none_or(|t| normalise(t) != normalise(fr)) {
                        child(Some(fr), element, false);
                    }
                }
                if let Some(t) = to {
                    child(Some(t), element, true);
                }
            }
        } else if OUTLINE_RESETS.contains(&kind) {
            match dn {
                Some(dn) if kind != "rename" => {
                    self.dims.remove(&dn);
                    self.stale.insert(dn);
                }
                _ => {
                    self.base_ok = false;
                    self.stale.extend(self.dims.drain().map(|(k, _)| k));
                }
            }
        }
    }
}

fn set_rule_texts(cube: &mut Value, texts: &[(usize, String)]) {
    if let Some(rules) = cube.get_mut("rules").and_then(|r| r.as_array_mut()) {
        for (i, t) in texts {
            if rules[*i].is_object() {
                rules[*i]["rule"] = json!(t);
            } else {
                rules[*i] = json!(t);
            }
        }
    }
}

/// What add_cube_dimension and remove_cube_dimension replace: rule texts (per cube, per rule
/// index), the cube's order and added_at, the dimension's default.
fn cube_dimension_was(cube: &Value, dim: &Value) -> Value {
    json!({"rules": {}, "order": cube.get("order").cloned().unwrap_or(Value::Null), "added_at": cube.get("added_at").cloned().unwrap_or(Value::Null),
           "removed_at": cube.get("removed_at").cloned().unwrap_or(Value::Null), "default": dim.get("default").cloned().unwrap_or(Value::Null)})
}

/// restructure_cube add (Dec 6; structure.py _add_cube_dimension): the dimension goes last in
/// the cube's stored dimensions (its place in the order people see is `order`), the cube
/// records the element its cells go to (added_at), a flat dimension without a default gets
/// that element as its default, and every other cube's rule reading the cube pins the
/// dimension at `pin`. Rule texts are rewritten against the model before the change.
fn add_cube_dimension(doc: &mut Value, op: &Value) -> Value {
    let cname = named(&mut doc["cubes"], &op["cube"])["name"].as_str().unwrap_or_default().to_string();
    let dname = named(&mut doc["dimensions"], &op["dimension"])["name"].as_str().unwrap_or_default().to_string();
    let at = op["at"].as_str().unwrap_or_default().to_string();
    let pin = op["pin"].as_str().unwrap_or_default().to_string();
    let cube_now = named(&mut doc["cubes"], &op["cube"]).clone();
    let mut was = cube_dimension_was(&cube_now, named(&mut doc["dimensions"], &op["dimension"]));
    if let Some(back) = op.get("put_back").filter(|b| b.is_object()) {
        // Dec 7 (structure.py _add_cube_dimension): the undo of a remove (revert, restore): the
        // dimension back where it was, with the rule texts, order, added_at, removed_at and
        // default the remove replaced.
        put_rule_texts(doc, &back["rules"], &mut was);
        let cube = named(&mut doc["cubes"], &op["cube"]);
        let mut dims = cube["dimensions"].as_array().cloned().unwrap_or_default();
        let at = back["position"].as_u64().map(|p| p as usize).filter(|&p| p <= dims.len()).unwrap_or(dims.len());
        dims.insert(at, json!(dname));
        cube["dimensions"] = Value::Array(dims);
        put_keys(doc, op, back);
        return was;
    }
    let model = crate::compile::parse_model(doc).ok();
    if let (Some(model), Some(cubes)) = (model, doc["cubes"].as_array_mut()) {
        for c in cubes.iter_mut() {
            let name = c["name"].as_str().unwrap_or_default().to_string();
            if normalise(&name) == normalise(&cname) {
                continue;
            }
            let olds: Vec<String> = c["rules"].as_array().map(|rs| rs.iter().map(rule_text).collect()).unwrap_or_default();
            let changed: Vec<(usize, String)> = olds.iter().enumerate()
                .map(|(i, t)| (i, crate::compile::pin_rule(&model, t, &name, &cname, &dname, &pin)))
                .filter(|(i, t)| *t != olds[*i]).collect();
            if !changed.is_empty() {
                was["rules"][&name] = Value::Object(changed.iter().map(|(i, _)| (i.to_string(), json!(olds[*i]))).collect());
                set_rule_texts(c, &changed);
            }
        }
    }
    let cube = named(&mut doc["cubes"], &op["cube"]);
    let mut dims = cube["dimensions"].as_array().cloned().unwrap_or_default();
    dims.push(json!(dname));
    cube["dimensions"] = Value::Array(dims);
    if !cube.get("added_at").is_some_and(|a| a.is_object()) {
        cube["added_at"] = json!({});
    }
    cube["added_at"][&dname] = json!(at);
    let gone: serde_json::Map<String, Value> = cube.get("removed_at").and_then(|g| g.as_object()).into_iter().flatten()
        .filter(|(k, _)| normalise(k) != normalise(&dname)).map(|(k, v)| (k.clone(), v.clone())).collect();
    if gone.is_empty() {
        cube.as_object_mut().unwrap().shift_remove("removed_at");
    } else {
        cube["removed_at"] = Value::Object(gone);
    }
    if !op["order"].is_null() {
        cube["order"] = op["order"].clone();
    } else if let Some(order) = cube.get("order").and_then(|o| o.as_array()).filter(|o| !o.is_empty()).cloned() {
        let mut order = order;
        order.push(json!(dname));
        cube["order"] = Value::Array(order);
    }
    let dim = named(&mut doc["dimensions"], &op["dimension"]);
    if op["default"] == json!(true) && dim.get("default").is_none_or(|d| d.is_null()) {
        dim["default"] = json!(at);
    }
    was
}

/// Rule texts put back (per cube name, per rule index as text), what they were recorded in
/// `was["rules"]`.
fn put_rule_texts(doc: &mut Value, texts_of: &Value, was: &mut Value) {
    for c in doc["cubes"].as_array_mut().into_iter().flatten() {
        let name = c["name"].as_str().unwrap_or_default().to_string();
        let Some(texts) = texts_of.get(&name).and_then(|t| t.as_object()).filter(|t| !t.is_empty()) else { continue };
        let rules = c["rules"].as_array().cloned().unwrap_or_default();
        was["rules"][&name] = Value::Object(texts.keys().map(|i| (i.clone(), json!(rule_text(&rules[i.parse::<usize>().unwrap_or(0)])))).collect());
        let put: Vec<(usize, String)> = texts.iter().map(|(i, t)| (i.parse::<usize>().unwrap_or(0), t.as_str().unwrap_or_default().to_string())).collect();
        set_rule_texts(c, &put);
    }
}

/// The cube's order, added_at and removed_at and the dimension's default as `back` has them.
fn put_keys(doc: &mut Value, op: &Value, back: &Value) {
    let cube = named(&mut doc["cubes"], &op["cube"]);
    for key in ["order", "added_at", "removed_at"] {
        let obj = cube.as_object_mut().unwrap();
        if back[key].is_null() {
            obj.shift_remove(key);
        } else {
            obj.insert(key.into(), back[key].clone());
        }
    }
    let dim = named(&mut doc["dimensions"], &op["dimension"]).as_object_mut().unwrap();
    if back["default"].is_null() {
        dim.shift_remove("default");
    } else {
        dim.insert("default".into(), back["default"].clone());
    }
}

/// restructure_cube remove (Dec 7; structure.py _remove_cube_dimension): the dimension out of
/// the cube, keeping the cells at `keep`, the rule texts op["rules"] gives, and the kept leaf
/// recorded (removed_at). As the undo of an add (op["put_back"]): what the add replaced put
/// back instead. Returns what it replaced, with the dimension's position, for an add that puts
/// it back.
fn remove_cube_dimension(doc: &mut Value, op: &Value) -> Value {
    let back = op.get("put_back").cloned().unwrap_or(Value::Null);
    let dname = named(&mut doc["dimensions"], &op["dimension"])["name"].as_str().unwrap_or_default().to_string();
    let cube_now = named(&mut doc["cubes"], &op["cube"]).clone();
    let mut out = cube_dimension_was(&cube_now, named(&mut doc["dimensions"], &op["dimension"]));
    let position = cube_now["dimensions"].as_array().into_iter().flatten()
        .position(|d| normalise(d.as_str().unwrap_or_default()) == normalise(&dname)).unwrap_or(0);
    out["position"] = json!(position);
    let texts = if back.is_object() { back["rules"].clone() } else { op["rules"].clone() };
    put_rule_texts(doc, &texts, &mut out);
    let cube = named(&mut doc["cubes"], &op["cube"]);
    let dims: Vec<Value> = cube["dimensions"].as_array().into_iter().flatten()
        .filter(|d| normalise(d.as_str().unwrap_or_default()) != normalise(&dname)).cloned().collect();
    cube["dimensions"] = Value::Array(dims.clone());
    if back.is_object() {
        put_keys(doc, op, &back);
        return out;
    }
    let obj = cube.as_object_mut().unwrap();
    if let Some(order) = obj.get("order").and_then(|o| o.as_array()).filter(|o| !o.is_empty()).cloned() {
        let order: Vec<Value> = order.into_iter().filter(|d| normalise(d.as_str().unwrap_or_default()) != normalise(&dname)).collect();
        if order == dims {
            obj.shift_remove("order");
        } else {
            obj.insert("order".into(), Value::Array(order));
        }
    }
    let added: serde_json::Map<String, Value> = obj.get("added_at").and_then(|a| a.as_object()).into_iter().flatten()
        .filter(|(k, _)| normalise(k) != normalise(&dname)).map(|(k, v)| (k.clone(), v.clone())).collect();
    if added.is_empty() {
        obj.shift_remove("added_at");
    } else {
        obj.insert("added_at".into(), Value::Object(added));
    }
    let mut gone: serde_json::Map<String, Value> = obj.get("removed_at").and_then(|a| a.as_object()).into_iter().flatten()
        .filter(|(k, _)| normalise(k) != normalise(&dname)).map(|(k, v)| (k.clone(), v.clone())).collect();
    gone.insert(dname, op["keep"].clone());
    obj.insert("removed_at".into(), Value::Object(gone));
    out
}

pub(crate) fn document_with(doc: &Value, ops: &[Value]) -> Value {
    let mut out = doc.clone();
    apply_all(&mut out, ops);
    out
}

/// The operation that puts back what a committed operation (with its "was") replaced.
/// 8b.1 (structure.py _rename): rule texts are rewritten against the model before the rename,
/// then the document.
fn rename(doc: &mut Value, op: &Value) {
    // Dec 10: the model is parsed only when some rule's text can name what is renamed
    // (renames::may_name); the others keep their texts.
    let check = crate::renames::check_rename_filter();
    let any = doc["cubes"].as_array().into_iter().flatten()
        .any(|c| c["rules"].as_array().into_iter().flatten().any(|r| crate::renames::may_name(&rule_text(r), op)))
        || doc["rights"].as_array().into_iter().flatten().any(|r| r["rule"].as_str().is_some_and(|t| crate::renames::may_name(t, op)));
    let texts: Vec<Vec<String>> = match (any || check).then(|| crate::compile::parse_model(doc)) {
        None => Vec::new(),
        Some(Ok(model)) => doc["cubes"].as_array().map(|cs| cs.iter().map(|c| {
            let cname = c["name"].as_str().unwrap_or_default();
            c["rules"].as_array().map(|rs| rs.iter().map(|r| {
                let t = rule_text(r);
                if !crate::renames::may_name(&t, op) {
                    if check {
                        let full = crate::compile::rename_rule(&model, &t, cname, op);
                        assert_eq!(full, t, "NIISA_CHECK_RENAME_FILTER: a rule the filter passed over changes under {op}");
                    }
                    return t;
                }
                crate::compile::rename_rule(&model, &t, cname, op)
            }).collect()).unwrap_or_default()
        }).collect()).unwrap_or_default(),
        Some(Err(_)) => Vec::new(), // a document that does not compile keeps its rule texts
    };
    // Security step 4a (structure.py rename_rights): a rights rule's text is an expression, renamed as a rule of its cube.
    let rights: Vec<Option<String>> = match doc["rights"].as_array().filter(|rs| rs.iter().any(|r| r["rule"].as_str().is_some_and(|t| crate::renames::may_name(t, op))))
        .map(|_| crate::compile::parse_model(doc)) {
        Some(Ok(model)) => doc["rights"].as_array().unwrap().iter().map(|r| {
            let (Some(t), Some(c)) = (r["rule"].as_str(), r["cube"].as_str()) else { return None };
            let full = crate::compile::rename_rule(&model, &format!("{RIGHTS_PREFIX}{t}"), c, op);
            Some(full.strip_prefix(RIGHTS_PREFIX).map_or_else(|| t.to_string(), String::from))
        }).collect(),
        _ => Vec::new(),
    };
    crate::renames::rename_document(doc, op);
    for (r, new) in doc.get_mut("rights").and_then(|v| v.as_array_mut()).into_iter().flatten().zip(rights) {
        if let (Some(t), true) = (new, r.is_object()) {
            r["rule"] = json!(t);
        }
    }
    if let Some(cubes) = doc["cubes"].as_array_mut() {
        for (c, new) in cubes.iter_mut().zip(texts) {
            if let Some(rules) = c.get_mut("rules").and_then(|r| r.as_array_mut()) {
                for (r, t) in rules.iter_mut().zip(new) {
                    if r.is_object() {
                        r["rule"] = json!(t);
                    } else {
                        *r = json!(t);
                    }
                }
            }
        }
    }
}

pub(crate) fn undo_of(h: &Value) -> Option<Value> {
    if h["op"] == "save_link" || h["op"] == "delete_link" {
        let was = h.get("was").cloned().unwrap_or(Value::Null);
        return Some(if was.is_null() {
            json!({"op": "delete_link", "link": h["link"]})
        } else {
            json!({"op": "save_link", "link": h["link"], "definition": was})
        });
    }
    if h["op"] == "delete_attribute" || h["op"] == "restore_attribute" {
        return Some(json!({"op": if h["op"] == "delete_attribute" { "restore_attribute" } else { "delete_attribute" }, "dimension": h["dimension"], "attribute": h["attribute"]}));
    }
    if h["op"] == "delete_dimension" || h["op"] == "restore_dimension" {
        return Some(json!({"op": if h["op"] == "delete_dimension" { "restore_dimension" } else { "delete_dimension" }, "dimension": h["dimension"]}));
    }
    if h["op"] == "delete_cube" || h["op"] == "restore_cube" {
        return Some(json!({"op": if h["op"] == "delete_cube" { "restore_cube" } else { "delete_cube" }, "cube": h["cube"]}));
    }
    if h["op"] == "delete_element" {
        let mut back = json!({"op": "restore_element", "dimension": h["dimension"], "element": h["element"]});
        for k in ["parents", "children", "metadata"] {
            back[k] = h["was"][k].clone();
        }
        if let Some(t) = h["was"].get("hierarchies") {
            back["hierarchies"] = t.clone();
        }
        if let Some(g) = h["was"].get("grants") {
            back["grants"] = g.clone(); // security step 1a: its grants come back with it
        }
        return Some(back);
    }
    if h["op"] == "restore_element" {
        return Some(json!({"op": "delete_element", "dimension": h["dimension"], "element": h["element"]}));
    }
    if h["op"] == "move_element" {
        let mut back = json!({"op": "move_element", "dimension": h["dimension"], "element": h["element"], "from": h["to"], "to": h["from"]});
        if !h["from"].is_null() {
            back["weight"] = h["was"]["weight"].clone();
            back["before"] = h["was"]["before"].clone();
            let same = h["to"].as_str().is_some_and(|t| normalise(t) == normalise(h["from"].as_str().unwrap_or_default()));
            if same && back["before"].is_null() {
                back["last"] = json!(true); // it was last: a reweight's before null would keep the place it has now
            }
        }
        return Some(back);
    }
    if h["op"] == "rename" || h["op"] == "relink" {
        let mut back = json!({"op": h["op"]});
        if h["op"] == "relink" {
            back["link"] = h["link"].clone();
        }
        back["kind"] = h["kind"].clone();
        if h["dimension"].as_str().is_some_and(|d| !d.is_empty()) {
            back["dimension"] = h["dimension"].clone();
        }
        back["from"] = h["to"].clone();
        back["to"] = h["from"].clone();
        return Some(back);
    }
    let was = h.get("was").cloned().unwrap_or(Value::Null);
    if h["op"] == "add_cube_dimension" {
        return Some(json!({"op": "remove_cube_dimension", "cube": h["cube"], "dimension": h["dimension"], "keep": h["at"], "pin": h["pin"], "put_back": was}));
    }
    if h["op"] == "remove_cube_dimension" {
        if h.get("put_back").is_none() || h["pin"].is_null() {
            // Dec 7: a remove (restructure_cube): the dimension back as it was
            return Some(json!({"op": "add_cube_dimension", "cube": h["cube"], "dimension": h["dimension"], "at": h["keep"], "put_back": was}));
        }
        return Some(json!({"op": "add_cube_dimension", "cube": h["cube"], "dimension": h["dimension"], "at": h["keep"], "pin": h["pin"],
                           "order": was.get("order").cloned().unwrap_or(Value::Null), "default": !was["default"].is_null()}));
    }
    if is_add_op(h) {
        return None; // kept until 8b can delete; revert empties their cells
    }
    if is_rights_op(h) {
        if was.is_null() {
            return (h["op"] == "save_rights").then(|| {
                let mut m = Map::new();
                m.insert("op".into(), json!("delete_rights"));
                m.insert("role".into(), h["role"].clone());
                m.insert("cube".into(), h["cube"].clone());
                if h["slice"].as_object().is_some_and(|x| !x.is_empty()) {
                    m.insert("slice".into(), h["slice"].clone());
                }
                Value::Object(m)
            });
        }
        let mut m = Map::new();
        m.insert("op".into(), json!("save_rights"));
        for (k, v) in was.as_object().into_iter().flatten() {
            m.insert(k.clone(), v.clone());
        }
        return Some(Value::Object(m));
    }
    if is_grant_op(h) {
        if was.is_null() {
            return (h["op"] == "save_grant").then(|| {
                let mut m = Map::new();
                for (k, v) in [("op", json!("delete_grant")), ("dimension", h["dimension"].clone()), ("role", h["role"].clone())] {
                    m.insert(k.into(), v);
                }
                put_grant_on(&mut m, h);
                Value::Object(m)
            });
        }
        let mut m = Map::new();
        for (k, v) in [("op", json!("save_grant")), ("dimension", h["dimension"].clone()), ("role", was["role"].clone())] {
            m.insert(k.into(), v);
        }
        put_grant_on(&mut m, &was);
        m.insert("right".into(), was["right"].clone());
        return Some(Value::Object(m));
    }
    if is_subset_op(h) {
        return Some(if was.is_null() {
            json!({"op": "delete_subset", "dimension": h["dimension"], "subset": h["subset"]})
        } else {
            json!({"op": "save_subset", "dimension": h["dimension"], "subset": h["subset"], "definition": was})
        });
    }
    if is_rule_op(h) {
        if was.is_null() {
            return (h["op"] == "save_rule").then(|| json!({"op": "delete_rule", "cube": h["cube"], "rule": h["rule"]}));
        }
        return Some(json!({"op": "save_rule", "cube": h["cube"], "rule": h["rule"], "definition": was["definition"], "before": was["before"]}));
    }
    let mut back = json!({"op": "set_metadata", "target": h["target"], "set": was});
    if crate::compile::ledger::retypes(&back) {
        back["round"] = json!(true); // 8b.2: values written at the wider type are rounded back
    }
    Some(back)
}

/// Element and cube ids from one model to another, by name (8a.4; api.py _Move). Compiling with
/// the base's ledger keeps every committed id, but names a sandbox added get ids in document
/// order, so a later change, an undo or a refresh can give them other ids. A cell whose element
/// or cube is gone has nowhere to go (None).
pub(crate) struct Move {
    same: bool,
    cubes: Vec<Option<usize>>,
    cube_dims: Vec<Vec<usize>>,
    dims: Vec<Option<Vec<Option<u32>>>>, // per old dimension: new ids, or None for the same ids
    /// Per old cube: None when its dimensions stay; else how its coordinates map (Shape).
    shapes: Vec<Option<Shape>>,
}

/// How a cube's coordinates map when its dimensions changed (restructure_cube add, Dec 6;
/// api.py _Move._shape): per position of the new cube, an old position or the element a
/// dimension added to it holds (its added_at); the old positions whose dimension is gone,
/// with the element a cell must hold there to move (the old cube's added_at). Nowhere: a
/// dimension added or gone without added_at.
enum Shape {
    Plan { plan: Vec<Src>, gone: Vec<(usize, u32)> },
    /// Dec 8: no cell goes anywhere (a remove with keep sum, or its undo: the cube's cells are
    /// set aside whole), with the old and new numbers of dimensions.
    Nowhere(usize, usize),
}

#[derive(Clone, Copy, Debug)]
enum Src {
    Old(usize),
    At(u32),
}

/// A committed change of a cube's dimensions (restructure_cube add and its undo, Dec 6), as its
/// commit record and state.json keep it: a cell written before `version` (in a data file, a
/// segment, a log record, a load's or history file) has the cube's old shape, and reaches the
/// new one by `forward`. One to one (an added dimension's cells sit on one element; a removed
/// one keeps only the cells on it), so each cell goes on its own.
#[derive(Clone, Debug)]
pub struct Reshape {
    pub version: u64,
    pub cube: usize,
    plan: Vec<Src>,
    gone: Vec<(usize, u32)>,
    /// Dec 8: every cell dropped (Shape::Nowhere): the old and new numbers of dimensions.
    all: Option<(usize, usize)>,
}

impl Reshape {
    pub fn to_json(&self) -> Value {
        let mut j = json!({"v": self.version, "cube": self.cube,
               "plan": self.plan.iter().map(|s| match *s { Src::Old(p) => json!(["old", p]), Src::At(e) => json!(["at", e]) }).collect::<Vec<_>>(),
               "gone": self.gone.iter().map(|&(p, e)| json!([p, e])).collect::<Vec<_>>()});
        if let Some((o, n)) = self.all {
            j["all"] = json!([o, n]);
        }
        j
    }

    pub fn from_json(v: &Value) -> Result<Reshape, String> {
        let bad = || format!("bad reshape: {v}");
        let n = |x: &Value| x.as_u64().ok_or_else(bad);
        let plan = v["plan"].as_array().ok_or_else(bad)?.iter().map(|s| match s[0].as_str() {
            Some("old") => Ok(Src::Old(n(&s[1])? as usize)),
            Some("at") => Ok(Src::At(n(&s[1])? as u32)),
            _ => Err(bad()),
        }).collect::<Result<Vec<_>, String>>()?;
        let gone = v["gone"].as_array().ok_or_else(bad)?.iter().map(|g| Ok((n(&g[0])? as usize, n(&g[1])? as u32))).collect::<Result<Vec<_>, String>>()?;
        let all = match v.get("all") {
            Some(a) => Some((n(&a[0])? as usize, n(&a[1])? as usize)),
            None => None,
        };
        Ok(Reshape { version: n(&v["v"])?, cube: n(&v["cube"])? as usize, plan, gone, all })
    }

    /// Whether cells can have nowhere to go: a dimension leaves the cube (Dec 7).
    pub fn drops(&self) -> bool {
        self.all.is_some() || !self.gone.is_empty()
    }

    /// The number of dimensions the cube has after.
    pub fn forward_len(&self) -> usize {
        self.all.map_or(self.plan.len(), |a| a.1)
    }

    /// The number of dimensions the cube had before.
    pub fn old_len(&self) -> usize {
        self.all.map_or_else(|| self.plan.iter().filter(|s| matches!(s, Src::Old(_))).count() + self.gone.len(), |a| a.0)
    }

    /// An old coordinate in the new shape; None: the cell has nowhere to go.
    pub fn forward(&self, c: &[u32]) -> Option<Vec<u32>> {
        if self.all.is_some() || c.len() != self.old_len() || self.gone.iter().any(|&(p, e)| c[p] != e) {
            return None;
        }
        Some(self.plan.iter().map(|s| match *s { Src::Old(p) => c[p], Src::At(e) => e }).collect())
    }

    /// A new coordinate in the old shape (a lookup in what was written before); None: no old
    /// cell went there.
    pub fn inverse(&self, c: &[u32]) -> Option<Vec<u32>> {
        if self.all.is_some() || c.len() != self.plan.len() {
            return None;
        }
        let mut out = vec![0u32; self.old_len()];
        for (q, s) in self.plan.iter().enumerate() {
            match *s {
                Src::Old(p) => out[p] = c[q],
                Src::At(e) if c[q] != e => return None,
                Src::At(_) => {}
            }
        }
        for &(p, e) in &self.gone {
            out[p] = e;
        }
        Some(out)
    }
}

/// The reshapes of cube `cube` after version `written`, oldest first: what a cell written then
/// goes through to reach the cube's shape now.
pub fn reshapes_after(all: &[Reshape], cube: usize, written: u64) -> Vec<&Reshape> {
    all.iter().filter(|r| r.cube == cube && r.version > written).collect()
}

/// A coordinate written at `written` in the cube's shape now (unchanged when no reshape came
/// after); None: it has nowhere to go.
pub fn reshape_forward(steps: &[&Reshape], c: &[u32]) -> Option<Vec<u32>> {
    let mut c = c.to_vec();
    for r in steps {
        c = r.forward(&c)?;
    }
    Some(c)
}

/// A coordinate now, in the shape of what was written before `steps`.
pub fn reshape_inverse(steps: &[&Reshape], c: &[u32]) -> Option<Vec<u32>> {
    let mut c = c.to_vec();
    for r in steps.iter().rev() {
        c = r.inverse(&c)?;
    }
    Some(c)
}

fn shape_of(old: &crate::model::Model, new: &crate::model::Model, t: &crate::renames::Translate, c: usize, to: usize) -> Option<Shape> {
    let (oc, nc) = (&old.cubes[c], &new.cubes[to]);
    let old_names: Vec<String> = oc.dims.iter().map(|&d| normalise(&t.dimension(&old.dims[d].name))).collect();
    let new_names: Vec<String> = nc.dims.iter().map(|&d| normalise(&new.dims[d].name)).collect();
    if old_names == new_names {
        return None;
    }
    // Dec 7 (api.py _Move._shape kept): where a cube without the dimension kept its cells
    // (removed_at), as a leaf of the dimension on the side that has it.
    let kept = |cube: &crate::model::Cube, dim: &crate::model::Dim, name: &str| -> Option<u32> {
        let (_, el) = cube.removed_at.iter().find(|(d, _)| d == name)?;
        let e = dim.names.iter().position(|x| normalise(x) == normalise(el))? as u32;
        dim.is_leaf[e as usize].then_some(e)
    };
    let mut plan = Vec::with_capacity(new_names.len());
    for (q, n) in new_names.iter().enumerate() {
        if let Some(p) = old_names.iter().position(|x| x == n) {
            plan.push(Src::Old(p));
        } else if let Some(&(_, e)) = nc.added_at.iter().find(|(p, _)| *p == q) {
            plan.push(Src::At(e));
        } else if let Some(e) = kept(oc, &new.dims[nc.dims[q]], n) {
            plan.push(Src::At(e));
        } else {
            return Some(Shape::Nowhere(old_names.len(), new_names.len()));
        }
    }
    let mut gone = Vec::new();
    for (p, n) in old_names.iter().enumerate() {
        if !new_names.contains(n) {
            match oc.added_at.iter().find(|(x, _)| *x == p).map(|&(_, e)| e).or_else(|| kept(nc, &old.dims[oc.dims[p]], n)) {
                Some(e) => gone.push((p, e)),
                None => return Some(Shape::Nowhere(old_names.len(), new_names.len())),
            }
        }
    }
    Some(Shape::Plan { plan, gone })
}

impl Move {
    pub(crate) fn same() -> Move {
        Move { same: true, cubes: vec![], cube_dims: vec![], dims: vec![], shapes: vec![] }
    }

    pub(crate) fn new(old: &crate::model::Model, new: &crate::model::Model) -> Move {
        if std::ptr::eq(old, new) {
            return Move::same();
        }
        let t = crate::renames::Translate::new(&old.renames, &new.renames); // 8b.1: renamed names follow their rename
        let cubes: Vec<Option<usize>> =
            old.cubes.iter().map(|c| new.cubes.iter().position(|n| normalise(&n.name) == normalise(&t.cube(&c.name)))).collect();
        let cubes = one_each(cubes, |i| normalise(&t.cube(&old.cubes[i].name)) != normalise(&old.cubes[i].name));
        let dim_to: Vec<Option<usize>> = old.dims.iter().map(|od| new.dims.iter().position(|n| normalise(&n.name) == normalise(&t.dimension(&od.name)))).collect();
        let dim_to = one_each(dim_to, |i| normalise(&t.dimension(&old.dims[i].name)) != normalise(&old.dims[i].name));
        let (full, check) = (std::env::var("NIISA_FULL_MOVE").is_ok_and(|v| v == "1"), std::env::var("NIISA_CHECK_MOVE").is_ok_and(|v| v == "1"));
        let dims: Vec<Option<Vec<Option<u32>>>> = old.dims.iter().zip(&dim_to).map(|(od, to)| {
            let Some(nd) = to.map(|x| &new.dims[x]) else {
                return Some(vec![None; od.names.len()]);
            };
            // Dec 25 (1M-element changes): every old element under the same name at the same id,
            // no name renamed and none shared by two elements of either dimension: each goes to
            // its own id, found without an index of every name (0.2 s a time at 1M elements).
            // NIISA_FULL_MOVE=1 maps by name always; NIISA_CHECK_MOVE=1 does both and compares.
            let quick = !full && t.keeps_element_names() && od.distinct && nd.distinct && nd.names.len() >= od.names.len()
                && od.names.iter().zip(&nd.names).all(|(a, b)| a == b);
            if quick && !check {
                return None;
            }
            let by: std::collections::HashMap<String, u32> = nd.names.iter().enumerate().map(|(i, n)| (normalise(n), i as u32)).collect();
            let ids: Vec<Option<usize>> = od.names.iter().map(|n| by.get(&normalise(&t.element(&od.name, n))).map(|&x| x as usize)).collect();
            let ids: Vec<Option<u32>> = one_each(ids, |i| normalise(&t.element(&od.name, &od.names[i])) != normalise(&od.names[i])).into_iter().map(|x| x.map(|v| v as u32)).collect();
            let same = ids.iter().enumerate().all(|(i, x)| *x == Some(i as u32));
            assert!(!quick || same, "NIISA_CHECK_MOVE: dimension '{}' maps by name to other ids than its own", od.name);
            if same { None } else { Some(ids) }
        }).collect();
        let shapes: Vec<Option<Shape>> = cubes.iter().enumerate().map(|(c, to)| to.and_then(|to| shape_of(old, new, &t, c, to))).collect();
        let same = dims.iter().all(|d| d.is_none()) && cubes.iter().enumerate().all(|(i, c)| *c == Some(i)) && old.cubes.len() <= new.cubes.len()
            && shapes.iter().all(|s| s.is_none());
        Move { same, cubes, cube_dims: old.cubes.iter().map(|c| c.dims.clone()).collect(), dims, shapes }
    }

    pub(crate) fn is_same(&self) -> bool {
        self.same
    }

    /// For the derive log: the old dimensions whose elements change ids, and cubes that move or change shape.
    pub(crate) fn dims_moved(&self) -> Vec<usize> {
        self.dims.iter().enumerate().filter(|(_, d)| d.is_some()).map(|(i, _)| i).collect()
    }

    pub(crate) fn cubes_moved(&self) -> Vec<usize> {
        self.cubes.iter().enumerate().filter(|(i, c)| **c != Some(*i) || self.shapes.get(*i).is_some_and(|s| s.is_some())).map(|(i, _)| i).collect()
    }

    /// Dec 8: element `e` of old dimension `d` in the new model (by name; None: it is gone).
    pub(crate) fn elem(&self, d: usize, e: u32) -> Option<u32> {
        if self.same {
            return Some(e);
        }
        match self.dims.get(d) {
            Some(Some(ids)) => ids.get(e as usize).copied().flatten(),
            _ => Some(e),
        }
    }

    /// Whether old cube `c`'s cells change shape (restructure_cube add or its undo).
    pub(crate) fn reshaped(&self, c: usize) -> bool {
        !self.same && self.shapes.get(c).is_some_and(|s| s.is_some())
    }

    /// coord, in place: the new cube, or None when the cell has nowhere to go. `coord` holds
    /// the old cube's coordinate at its start and has room for the new cube's (MAXD); the new
    /// coordinate is the first ndims(new cube) of it after.
    pub(crate) fn coord_into(&self, c: usize, coord: &mut [u32]) -> Option<usize> {
        if self.same {
            return Some(c);
        }
        let to = (*self.cubes.get(c)?)?;
        let n = self.cube_dims[c].len();
        let shape = self.shapes.get(c).and_then(|s| s.as_ref());
        let mut dropped = [false; crate::model::MAXD];
        if let Some(Shape::Plan { gone, .. }) = shape {
            if gone.iter().any(|&(p, e)| coord[p] != e) {
                return None;
            }
            for &(p, _) in gone {
                dropped[p] = true;
            }
        }
        for (p, e) in coord[..n].iter_mut().enumerate() {
            // A position the move drops keeps no element: its dimension may not be on the other
            // side at all (Dec 6: a dimension made and added in one sandbox, its cells mapped
            // to the base for diff_sandbox and the commit's old values, mapped nowhere).
            if dropped[p] {
                continue;
            }
            if let Some(ids) = &self.dims[self.cube_dims[c][p]] {
                *e = (*ids.get(*e as usize)?)?;
            }
        }
        match shape {
            None => {}
            Some(Shape::Nowhere(..)) => return None,
            Some(Shape::Plan { plan, .. }) => {
                let mut old = [0u32; crate::model::MAXD];
                old[..n].copy_from_slice(&coord[..n]);
                for (q, src) in plan.iter().enumerate() {
                    coord[q] = match *src { Src::Old(p) => old[p], Src::At(e) => e };
                }
            }
        }
        Some(to)
    }

    /// The reshapes this move makes, as a commit at `version` records them (by the new cube's
    /// index; committed cubes keep theirs).
    pub(crate) fn reshapes(&self, version: u64) -> Vec<Reshape> {
        self.shapes.iter().enumerate().filter_map(|(c, s)| match s {
            Some(Shape::Plan { plan, gone }) => Some(Reshape { version, cube: self.cubes[c]?, plan: plan.clone(), gone: gone.clone(), all: None }),
            // Dec 8: every cell set aside (api.py _reshape_history: a shape of False)
            Some(Shape::Nowhere(o, n)) => Some(Reshape { version, cube: self.cubes[c]?, plan: vec![], gone: vec![], all: Some((*o, *n)) }),
            _ => None,
        }).collect()
    }

    /// The number of dimensions old cube `c`'s cells have after the move.
    fn new_len(&self, c: usize) -> usize {
        match self.shapes.get(c).and_then(|s| s.as_ref()) {
            Some(Shape::Plan { plan, .. }) => plan.len(),
            _ => self.cube_dims[c].len(),
        }
    }

    /// The new index of old cube `c`, if it is still there.
    pub(crate) fn cube_of(&self, c: usize) -> Option<usize> {
        if self.same { Some(c) } else { self.cubes.get(c).copied().flatten() }
    }

    /// The new index of old cube `c` when every element of its dimensions keeps its id (its
    /// cells keep their coordinates).
    pub(crate) fn keeps_ids(&self, c: usize) -> Option<usize> {
        if self.same {
            return Some(c);
        }
        let to = self.cube_of(c)?;
        (self.shapes.get(c).is_none_or(|s| s.is_none()) && self.cube_dims[c].iter().all(|&d| self.dims[d].is_none())).then_some(to)
    }

    pub(crate) fn coord(&self, c: usize, coord: &[u32]) -> Option<(usize, Vec<u32>)> {
        if self.same {
            return Some((c, coord.to_vec()));
        }
        let mut buf = [0u32; crate::model::MAXD];
        buf[..coord.len()].copy_from_slice(coord);
        let to = self.coord_into(c, &mut buf)?;
        Some((to, buf[..self.new_len(c)].to_vec()))
    }

    pub(crate) fn key(&self, k: &crate::api::CellKey) -> Option<crate::api::CellKey> {
        self.coord(k.0, &k.1)
    }

    /// Writes moved, and the keys of those with nowhere to go.
    pub(crate) fn writes(&self, writes: &crate::api::Ordered<crate::api::Write>) -> (crate::api::Ordered<crate::api::Write>, Vec<crate::api::CellKey>) {
        if self.same {
            return (writes.clone(), Vec::new());
        }
        let mut out = crate::api::Ordered::default();
        let mut dropped = Vec::new();
        for (k, w) in writes.iter() {
            match self.key(k) {
                Some(to) => out.insert(to, w.clone()),
                None => dropped.push(k.clone()),
            }
        }
        (out, dropped)
    }

    /// Cells per cube, moved into the new model's cubes (`n` of them).
    pub(crate) fn cells(&self, cells: Vec<Vec<(Vec<u32>, i64)>>, n: usize) -> Vec<Vec<(Vec<u32>, i64)>> {
        let mut out: Vec<Vec<(Vec<u32>, i64)>> = vec![Vec::new(); n.max(if self.same { cells.len() } else { 0 })];
        for (c, list) in cells.into_iter().enumerate() {
            for (coord, v) in list {
                if let Some((c2, k2)) = self.coord(c, &coord) {
                    out[c2].push((k2, v));
                }
            }
        }
        for list in &mut out {
            list.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        }
        out
    }

    pub(crate) fn pattern(&self, c: usize, p: &crate::api::Pattern) -> Option<crate::api::Pattern> {
        if self.same {
            return Some(p.clone());
        }
        let mut shares = Vec::with_capacity(p.shares.len());
        for (coord, v) in &p.shares {
            shares.push((self.coord(c, coord)?.1, v.clone()));
        }
        let mut out = p.clone();
        out.shares = shares;
        Some(out)
    }
}

/// What replaying a sandbox's operations gives (Api::replay_ops): its own Side when they change
/// the model, its subset pools, the operations with their "was", and its writes moved to the
/// new model by name (`dropped`: the old keys of those with nowhere to go; `mv`: the move).
/// 5b.1: a rebuild `rebuild` made, for `install`.
pub(crate) struct Rebuilt<K> {
    built: Built<K>,
    /// The sandbox's text cells at the new numbers (None: they keep theirs).
    texts: Option<Vec<std::collections::BTreeMap<Vec<u32>, Option<u32>>>>,
    writes: crate::api::Ordered<crate::api::Write>,
}

/// 5b.1: the rebuild a structure call's plan pass asked for, then the one built beside readers.
pub enum RebuildSlot<K> {
    Pending { sandbox: String, ops: Vec<Value>, force: bool },
    Ready { sandbox: String, ops: Vec<Value>, force: bool, rebuilt: Res<Rebuilt<K>> },
}

/// What a plan pass's call stops with (never an answer: the call runs again to publish).
pub(crate) const DEFERRED: &str = "Deferred";

pub(crate) fn deferred() -> ApiError {
    ApiError { kind: DEFERRED, problem: "rebuild planned".into(), options: Vec::new(), suggestion: None }
}

pub(crate) struct Built<K> {
    pub side: Option<crate::api::Side<K>>,
    pub subsets: Vec<Vec<SubsetDef>>,
    pub structure: Vec<Value>,
    pub writes: crate::api::Ordered<crate::api::Write>,
    pub dropped: Vec<crate::api::CellKey>,
    pub mv: Move,
    /// Dec 8: how many of `writes` are cells a remove set aside, brought back (replay_ops_with).
    pub brought: usize,
    /// and how many text cells it brought back (they are writes)
    pub brought_texts: usize,
    /// Dec 8: how many cells removes with keep sum made (in the engine's inputs, not `writes`)
    pub summed: usize,
}

/// Dec 8: for a revert or restore past a remove, the cells set aside to bring back, keyed in the
/// sandbox's model (its version `since` and, for a revert, the one version `only`).
#[derive(Clone, Debug)]
pub(crate) struct BringBack {
    pub since: u64,
    pub only: Option<u64>,
    pub op_id: String,
}

fn internal_err(e: impl std::fmt::Display) -> ApiError {
    // A structure change builds a new engine, dropped on any error: stopped for the work budget,
    // nothing changed, which is the caller's to narrow, not a bug (the scale build's save_rule, Dec 3).
    crate::write::engine_err(e.to_string())
}

impl<K: Key> Api<K> {
    pub(crate) fn no_document() -> ApiError {
        structure_err("This model was loaded without its model document, so its structure cannot change.", vec![],
                      "Serve the model from its model directory (model.json).")
    }

    /// 8b.1: the renames a sandbox's model makes after the base's (its chain past the base's).
    pub(crate) fn side_renames(&self, model: &crate::model::Model) -> crate::renames::Renames {
        let skip = self.engine.model.renames.steps.len().min(model.renames.steps.len());
        crate::renames::Renames { steps: model.renames.steps[skip..].to_vec() }
    }

    /// The base's ledger: every dimension's elements and the cubes, in id order.
    pub(crate) fn base_ledger(&self) -> std::sync::Arc<Value> {
        // NIISA_CHECK_BASE_PARSE=1 makes it again and compares the kept one.
        let key = (self.engine.id, self.version);
        let kept = self.compiled.ledger.lock().unwrap().as_ref().filter(|(k, _)| *k == key).map(|(_, l)| l.clone());
        let check = std::env::var("NIISA_CHECK_BASE_PARSE").is_ok_and(|v| v == "1");
        if let Some(l) = kept.as_ref().filter(|_| !check) {
            return l.clone();
        }
        let m = &self.engine.model;
        let l = std::sync::Arc::new(json!({"dimensions": m.dims.iter().map(|d| json!({"name": d.name, "elements": d.names})).collect::<Vec<_>>(),
                                           "cubes": m.cubes.iter().map(|c| c.name.clone()).collect::<Vec<_>>()}));
        if let Some(k) = &kept {
            assert_eq!(**k, *l, "NIISA_CHECK_BASE_PARSE: the kept ledger differs from the base's names");
        }
        *self.compiled.ledger.lock().unwrap() = Some((key, l.clone()));
        l
    }

    /// Whether operations change the compiled model: rules, labels, additions, or a subset a rule targets.
    pub(crate) fn needs_model(&self, ops: &[Value]) -> bool {
        ops.iter().any(|op| {
            !is_subset_op(op) || self.rule_subsets.contains(&(op["dimension"].as_str().unwrap_or_default().to_string(),
                                                               normalise(op["subset"].as_str().unwrap_or_default())))
        })
    }

    /// Every cube's input cells as the engine holding `overlay` (None: the base) sees them, sorted.
    pub(crate) fn input_cells(&self, overlay: Option<u32>) -> Res<Vec<Vec<(Vec<u32>, i64)>>> {
        let engine = self.eng(overlay);
        let model = &engine.model;
        let mut out = Vec::new();
        for ci in 0..model.cubes.len() {
            let keep: Vec<Vec<bool>> = (0..model.ndims(ci)).map(|p| vec![true; model.dim(ci, p).names.len()]).collect();
            // The leaf store also holds the leaf cells rules calculate: inputs are the rest.
            let mut list = engine.cells_where(overlay, ci, &keep).map_err(internal_err)?;
            if !model.cubes[ci].rules.is_empty() {
                list.retain(|(c, _)| model.winning(ci, c, true).is_none());
            }
            out.push(list);
        }
        Ok(out)
    }

    /// Input cells with `writes` (keyed under `model`, whose cubes the cells grow to) applied.
    pub(crate) fn with_writes(cells: Vec<Vec<(Vec<u32>, i64)>>, writes: &crate::api::Ordered<crate::api::Write>, model: &crate::model::Model)
                              -> Res<Vec<Vec<(Vec<u32>, i64)>>> {
        // Dec 8: the writes' changes by cube, then each cube's cells sorted once (every cell went
        // into a BTreeMap: with 87M cells, more memory than the cells)
        let mut cells = cells;
        cells.resize(model.cubes.len().max(cells.len()), Vec::new());
        let mut changes: Vec<HashMap<Vec<u32>, Option<i64>>> = vec![HashMap::new(); cells.len()];
        for (k, w) in writes.iter() {
            let t = model.cell_type(k.0, &k.1);
            if t.text {
                continue;
            }
            // A cell where a rule stets holds its input in the cube's companion (#_input_C), where
            // the engine keeps it (load_inner's held_at) and the base's cells put it: the write
            // replaces it there (Dec 6: it went to the cube, and the companion's old input won,
            // so a revert across a structure change left a cell where a rule stets unchanged).
            let to = Self::input_at(model, k);
            if to.0 != k.0 {
                changes[k.0].insert(k.1.clone(), None);
            }
            let raw = match w.value.as_ref().and_then(|v| v.num()) {
                None => None,
                Some(d) => {
                    let raw = crate::num::parse_scaled(&d.plain(), t.scale).map_err(internal_err)? * 10i128.pow(t.store_scale() - t.scale);
                    Some(i64::try_from(raw).map_err(internal_err)?).filter(|&r| r != 0)
                }
            };
            changes[to.0].insert(to.1, raw);
        }
        Ok(cells.into_iter().zip(changes).map(|(mut cube, change)| {
            if !change.is_empty() {
                cube.retain(|(k, _)| !change.contains_key(k));
                cube.extend(change.into_iter().filter_map(|(k, v)| v.map(|v| (k, v))));
            }
            sorted_last(cube)
        }).collect())
    }

    /// Where an input to `k` is kept: the cube's companion (#_input_C) where a rule stets on a
    /// leaf (load_inner's held_at), else the cube.
    pub(crate) fn input_at(model: &crate::model::Model, k: &crate::api::CellKey) -> crate::api::CellKey {
        match model.cubes[k.0].held.filter(|_| model.is_leaf_coord(k.0, &k.1)
                                             && model.winning(k.0, &k.1, true).is_some_and(|ri| model.cubes[k.0].rules[ri].stet_ref.is_some())) {
            Some(hc) => (hc, k.1.clone()),
            None => k.clone(),
        }
    }

    /// The model the base document with `ops` compiles to (the base's ledger keeps every
    /// committed id), its meta and the document. Refused when it is not additive (8a.4).
    pub(crate) fn compile_ops(&self, ops: &[Value]) -> Res<(crate::model::Model, crate::meta::Meta, Value)> {
        self.compile_ops_export(ops).map(|(r, m, d, _)| (r, m, d))
    }

    /// compile_ops, with the engine's cubes (export_cubes) it built the runtime model from.
    pub(crate) fn compile_ops_export(&self, ops: &[Value]) -> Res<(crate::model::Model, crate::meta::Meta, Value, Value)> {
        {
            let mut ahead = self.compiled.ahead.lock().unwrap();
            if ahead.as_ref().is_some_and(|(o, id, v, _)| o.as_slice() == ops && *id == self.engine.id && *v == self.version) {
                return Ok(ahead.take().unwrap().3);
            }
        }
        let Some(source) = &self.source else { return Err(Self::no_document()) };
        let ledger = self.base_ledger();
        let renames = crate::renames::Renames::of(ops); // 8b.1: a rename keeps its id, so the ledger takes the new name
        let t = std::time::Instant::now();
        let doc = document_with(source, ops);
        phase("compile document_with", t);
        let t = std::time::Instant::now();
        let renamed;
        let names = if renames.steps.is_empty() { &ledger } else { renamed = renames.ledger(&ledger); &renamed }; // Dec 25: no copy of 1M names when nothing is renamed
        let base = self.base_parsed(source, &ledger)?;
        let base = &*base;
        phase("compile parse base", t);
        let t = std::time::Instant::now();
        // Dec 25: an add under a total takes the dimensions from the base's compiled model
        // (parse_model_from). NIISA_FULL_DIM_PATCH=1 parses them; NIISA_CHECK_DIM_PATCH=1 does
        // both and compares.
        let check = std::env::var("NIISA_CHECK_DIM_PATCH").is_ok_and(|v| v == "1");
        let patched = (renames.steps.is_empty() && !std::env::var("NIISA_FULL_DIM_PATCH").is_ok_and(|v| v == "1"))
            .then(|| crate::compile::parse_model_from(&doc, &ledger, source, base)).flatten();
        if std::env::var("NIISA_DERIVE_LOG").is_ok() {
            eprintln!("dimensions: {}", if patched.is_some() { "from the base" } else { "parsed" });
        }
        let model = match patched {
            Some(Ok(m)) if check => {
                let full = crate::compile::parse_model_with(&doc, Some(names)).map_err(from_compile)?;
                assert_eq!(crate::compile::export_cubes(&m), crate::compile::export_cubes(&full), "NIISA_CHECK_DIM_PATCH: the cubes differ");
                assert_eq!(crate::compile::export_model(&m), crate::compile::export_model(&full), "NIISA_CHECK_DIM_PATCH: the model differs");
                assert_eq!(crate::compile::export_api(&m), crate::compile::export_api(&full), "NIISA_CHECK_DIM_PATCH: the api differs");
                if let Some(d) = crate::compile::dims_differ(&m, &full) {
                    panic!("NIISA_CHECK_DIM_PATCH: the dimensions differ: {d}");
                }
                m
            }
            Some(r) => r.map_err(from_compile)?,
            None => crate::compile::parse_model_with(&doc, Some(names)).map_err(from_compile)?,
        };
        let model = std::sync::Arc::new(model);
        *self.compiled.last.lock().unwrap() = Some((ops.to_vec(), self.engine.id, model.clone()));
        let model = &*model;
        phase("compile parse", t);
        let t = std::time::Instant::now();
        let mut types = crate::compile::ledger::retyped(ops);
        types.grown = self.grown(ops).iter().map(|op| (normalise(op["dimension"].as_str().unwrap_or_default()), normalise(op["under"].as_str().unwrap_or_default()))).collect();
        types.reshaped = ops.iter().filter(|op| op["op"] == "add_cube_dimension" || op["op"] == "remove_cube_dimension")
            .map(|op| normalise(op["cube"].as_str().unwrap_or_default())).collect();
        let changes = crate::compile::ledger::structure_changes_typed(&base, model, &renames, &crate::compile::ledger::moved_elements(ops), &types);
        if !changes.is_empty() {
            let n = changes.len();
            return Err(structure_err(format!("This changes {n} thing{} the committed data depends on; only additions are allowed for now.", if n == 1 { "" } else { "s" }),
                                     changes, "Add new elements, totals, hierarchies, attributes, dimensions and cubes beside the existing ones. Moves, deletes, renames and type changes come with 8b."));
        }
        phase("compile changes", t);
        // Dec 25: the runtime model (from the engine's cubes) and the meta are made side by side,
        // from the same compiled model (0.6 s each at 1M elements).
        let ((export, runtime), meta) = rayon::join(|| {
            let t = std::time::Instant::now();
            let export = crate::compile::export_cubes(model);
            phase("compile export_cubes", t);
            let t = std::time::Instant::now();
            let runtime = crate::compile::runtime_model(model, &export);
            phase("compile runtime_model", t);
            (export, runtime)
        }, || {
            let t = std::time::Instant::now();
            let meta = crate::compile::meta_of(model);
            phase("compile meta_of", t);
            meta
        });
        let t = std::time::Instant::now();
        let mut runtime = runtime.map_err(internal_err)?;
        runtime.renames = self.engine.model.renames.then(&renames);
        let mut meta = meta.map_err(internal_err)?;
        for (d, base) in meta.dimensions.iter_mut().zip(&self.meta.dimensions) {
            d.attr_aliases = base.attr_aliases.clone(); // aliases resolve from the committed attribute values, as in the base
        }
        phase("compile meta", t);
        Ok((runtime, meta, doc, export))
    }

    /// Dec 11: the base's document parsed with the base's ledger, kept until the next commit (or
    /// model rename): every structure change parsed it again, 1.5 s at full size, and the base's
    /// export (engine_export) a second time. NIISA_CHECK_BASE_PARSE=1 parses again and compares
    /// the kept one's exports.
    pub(crate) fn base_parsed(&self, source: &Value, ledger: &Value) -> Res<std::sync::Arc<crate::compile::Model>> {
        let kept = self.compiled.base.lock().unwrap().as_ref().filter(|(id, _)| *id == self.engine.id).map(|(_, m)| m.clone());
        if std::env::var("NIISA_DERIVE_LOG").is_ok() {
            eprintln!("base parse: {}", if kept.is_some() { "kept" } else { "parsed" });
        }
        let check = std::env::var("NIISA_CHECK_BASE_PARSE").is_ok_and(|v| v == "1");
        if let Some(m) = kept.as_ref().filter(|_| !check) {
            return Ok(m.clone());
        }
        let model = std::sync::Arc::new(crate::compile::parse_model_with(source, Some(ledger)).map_err(from_compile)?);
        if let Some(k) = &kept {
            assert_eq!(crate::compile::export_cubes(k), crate::compile::export_cubes(&model), "NIISA_CHECK_BASE_PARSE: the kept base's cubes differ");
            assert_eq!(crate::compile::export_model(k), crate::compile::export_model(&model), "NIISA_CHECK_BASE_PARSE: the kept base's model differs");
            assert_eq!(crate::compile::export_api(k), crate::compile::export_api(&model), "NIISA_CHECK_BASE_PARSE: the kept base's api differs");
        }
        *self.compiled.base.lock().unwrap() = Some((self.engine.id, model.clone()));
        Ok(model)
    }

    /// Dec 11: after a structure commit (`ops`, made on the base engine `was`), the document the
    /// sandbox's last compile parsed is the new base's document, parsed with the same ids: kept,
    /// so the next structure change does not parse it again. Only when that compile was of
    /// exactly these operations on that base; NIISA_CHECK_BASE_PARSE parses again and compares.
    pub(crate) fn seed_base_parsed(&self, ops: &[Value], was: u64) {
        let last = self.compiled.last.lock().unwrap().take();
        let seeded = last.filter(|(o, on, _)| *on == was && o.len() == ops.len()
                                 && o.iter().map(without_was).eq(ops.iter().map(without_was))).map(|(_, _, m)| m);
        if std::env::var("NIISA_DERIVE_LOG").is_ok() {
            eprintln!("base parse: {}", if seeded.is_some() { "seeded by the commit" } else { "not seeded" });
        }
        if let Some(m) = seeded {
            *self.compiled.base.lock().unwrap() = Some((self.engine.id, m));
        }
    }

    fn load_err(&self, e: String) -> ApiError {
        if e == crate::engine::OVER_BUDGET {
            crate::write::budget_err()
        } else if e == crate::engine::SANDBOX_TOO_LARGE {
            crate::write::sandbox_size_err()
        } else if e.contains("key bits") {
            if K::BITS < 128 {
                // The server widens its keys and runs the call again (server.rs serve).
                self.wants_wider.store(true, std::sync::atomic::Ordering::Relaxed);
            }
            structure_err(format!("The change makes {e}, more than the {}-bit cell keys niisa supports.", K::BITS), vec![],
                          "Split the cube, or give it fewer or smaller dimensions: a cell names one element of each, and their counts multiply.")
        } else {
            internal_err(e)
        }
    }

    /// The rebuild path: an engine built from `cells` under `model`. Refused when a rule would
    /// calculate a cell that holds an input, unless `clear` is given: then those inputs are left
    /// out and listed in it.
    /// A waiting engine (`load_waiting`) worked out: with the base's text cells where the new
    /// model keeps the base's numbers, else without text (given afterwards, as before).
    fn give_base_texts(&self, engine: &mut crate::engine::Engine<K>, same_numbers: bool) -> Res<()> {
        if same_numbers {
            self.feed_texts_with(engine, None).map_err(internal_err)
        } else {
            engine.give_texts(Vec::new()).map(|_| ()).map_err(internal_err)
        }
    }

    pub(crate) fn build_side(&self, runtime: crate::model::Model, meta: crate::meta::Meta, doc: Value, mut cells: Vec<Vec<(Vec<u32>, i64)>>,
                             mut clear: Option<&mut Vec<crate::api::CellKey>>) -> Res<crate::api::Side<K>> {
        let t = std::time::Instant::now();
        let mut clashes: Vec<(usize, Vec<u32>, usize)> = Vec::new();
        for (ci, list) in cells.iter().enumerate() {
            if runtime.cubes[ci].rules.is_empty() {
                continue;
            }
            for (c, _) in list {
                if let Some(ri) = runtime.winning(ci, c, true) {
                    if runtime.cubes[ci].rules[ri].stet_ref.is_none() {
                        clashes.push((ci, c.clone(), ri)); // a rule that stets holds the input (4b.2c; api.py _structured)
                    }
                }
            }
        }
        if !clashes.is_empty() {
            match clear.as_deref_mut() {
                None => {
                    let n = clashes.len();
                    let shown = clashes.iter().take(10).map(|(ci, c, ri)| {
                        let names: Vec<String> = c.iter().enumerate()
                            .map(|(p, &e)| meta.dimensions[meta.cubes[*ci].dims[p]].elements[e as usize].name.clone()).collect();
                        format!("{}: {} (rule '{}')", meta.cubes[*ci].name, names.join(", "), runtime.cubes[*ci].rules[*ri].name)
                    }).collect();
                    return Err(structure_err(format!("The rules would calculate {n} cell{} that hold inputs.", if n == 1 { "" } else { "s" }), shown,
                                             "Clear those cells in this sandbox first (write_cells with an empty value), or give the rule a target that leaves them alone."));
                }
                Some(clear) => {
                    for (ci, c, _) in clashes {
                        cells[ci].retain(|(k, _)| *k != c);
                        clear.push((ci, c));
                    }
                }
            }
        }
        // Worked out once with the base's text cells (docs/texts-before-rules.md), so the check
        // below sees rules as they will be; the sandbox's own text cells come after, as writes.
        // Only where the base's cells keep their numbers: otherwise worked out without text, and
        // given it afterwards at the new numbers (rebuild), as before.
        phase("build_side clashes", t);
        let same_numbers = Move::new(&self.engine.model, &runtime).is_same();
        let t = std::time::Instant::now();
        let mut engine = crate::engine::Engine::load_waiting(None, runtime, &cells).map_err(|e| self.load_err(e))?;
        phase("build_side engine", t);
        let t = std::time::Instant::now();
        self.give_base_texts(&mut engine, same_numbers)?;
        phase("build_side base texts", t);
        let t = std::time::Instant::now();
        // A rule that stets holds the inputs only where it stets; where it calculates, the input
        // would be hidden under its value, so it clashes too, unless the rule reads it with input()
        // (api.py _structured).
        let hides = |r: &crate::model::Rule| r.stet_ref.is_some() && !r.refs.iter().any(|x| x.held == 1);
        let mut hidden: Vec<(usize, Vec<u32>, usize)> = Vec::new();
        for (ci, list) in cells.iter().enumerate() {
            if !engine.model.cubes[ci].rules.iter().any(hides) {
                continue;
            }
            for (c, _) in list {
                if let Some(ri) = engine.model.winning(ci, c, true) {
                    if hides(&engine.model.cubes[ci].rules[ri]) && !engine.stets(None, ci, ri, c, true) {
                        hidden.push((ci, c.clone(), ri));
                    }
                }
            }
        }
        hidden.sort();
        phase("build_side hidden", t);
        if hidden.is_empty() {
            return Ok(crate::api::Side { engine, meta, doc: Some(doc), export: None });
        }
        match clear {
            None => {
                let n = hidden.len();
                let shown = hidden.iter().take(10).map(|(ci, c, ri)| {
                    let names: Vec<String> = c.iter().enumerate()
                        .map(|(p, &e)| meta.dimensions[meta.cubes[*ci].dims[p]].elements[e as usize].name.clone()).collect();
                    format!("{}: {} (rule '{}')", meta.cubes[*ci].name, names.join(", "), engine.model.cubes[*ci].rules[*ri].name)
                }).collect();
                Err(structure_err(format!("The rules would calculate {n} cell{} that hold inputs.", if n == 1 { "" } else { "s" }), shown,
                                  "Clear those cells in this sandbox first (write_cells with an empty value), or give the rule a target that leaves them alone."))
            }
            Some(clear) => {
                for (ci, c, _) in hidden {
                    cells[ci].retain(|(k, _)| *k != c);
                    clear.push((ci, c));
                }
                let runtime = engine.model;
                let mut engine = crate::engine::Engine::load_waiting(None, runtime, &cells).map_err(|e| self.load_err(e))?;
                self.give_base_texts(&mut engine, same_numbers)?;
                Ok(crate::api::Side { engine, meta, doc: Some(doc), export: None })
            }
        }
    }

    /// Replay operations over the current base (niisa_ref api.py _replay): a Side when they change
    /// the model (or `force`), the subset pools, each operation's "was", and `writes` (keyed under
    /// the model of the engine holding `old`, None: the base's) moved to the new model by name.
    /// The Side's engine holds the inputs of `old`'s engine as they are (`from_engine`), or the
    /// base's with the writes replayed.
    pub(crate) fn replay_ops(&self, ops: &[Value], writes: &crate::api::Ordered<crate::api::Write>, old: Option<u32>, from_engine: bool,
                             clear: Option<&mut Vec<crate::api::CellKey>>, force: bool) -> Res<Built<K>> {
        self.replay_ops_with(ops, writes, old, from_engine, clear, force, None)
    }

    /// replay_ops, with the cells a remove set aside brought back (Dec 8): they go into the new
    /// engine as it is built, with the other writes, so it works out every rule once (written
    /// into the sandbox afterwards, a batch at a time, each recalculated what depends on it:
    /// 462 s for 1.08M cells of the sales model).
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn replay_ops_with(&self, ops: &[Value], writes: &crate::api::Ordered<crate::api::Write>, old: Option<u32>, from_engine: bool,
                                  clear: Option<&mut Vec<crate::api::CellKey>>, force: bool, back: Option<&BringBack>) -> Res<Built<K>> {
        let mut brought = 0;
        let mut brought_texts = 0;
        let old_model = &self.eng(old).model;
        // 8b: a delete's clears are worked out again each time, from the base and the other writes.
        // Dec 26: the delete whose cells delete_element cleared through the write path first
        // (Api::clear_then_delete) is checked as an empty delete: those clears (writes of no
        // value at the element) are not the writes a delete must move or clear.
        let flagged = self.compiled.cleared_for_delete.lock().unwrap().clone()
            .filter(|(sid, _, _)| old.is_some_and(|o| self.sandboxes.iter().any(|s| s.overlay == o && &s.id == sid)));
        let is_flagged = |op: &Value| flagged.as_ref().is_some_and(|(_, d, e)| op["op"] == "delete_element"
            && normalise(op["dimension"].as_str().unwrap_or_default()) == *d && normalise(op["element"].as_str().unwrap_or_default()) == *e);
        let checked_ops: Vec<Value> = ops.iter().filter(|op| !is_flagged(op)).cloned().collect();
        let checked_writes = match &flagged {
            Some((_, d, e)) => {
                let model = &self.eng(old).model;
                let at = model.dims.iter().position(|x| normalise(&x.name) == *d)
                    .and_then(|di| self.eng(old).element_by_name(di, e).map(|el| (di, el as u32)));
                let mut w = writes.clone();
                if let Some((di, el)) = at {
                    w.retain(|k, v| !(v.value.is_none() && model.cubes.get(k.0).is_some_and(|c| c.dims.iter().enumerate().any(|(p, &x)| x == di && k.1.get(p) == Some(&el)))));
                }
                Some(w)
            }
            None => None,
        };
        let check_writes = checked_writes.as_ref().unwrap_or(writes);
        let deleting = if rebuild_only() {
            writes.iter().any(|(_, w)| w.op_id == json!(crate::api::DELETED)) || ops.iter().any(|op| op["op"] == "delete_element" || op["op"] == "delete_attribute")
        } else if flagged.is_some() {
            self.deletes_cells(&checked_ops, old, check_writes)
        } else {
            let d = self.deletes_cells(ops, old, writes);
            if d && std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                let marked = writes.iter().any(|(_, w)| w.op_id == json!(crate::api::DELETED));
                for op in ops.iter().filter(|op| op["op"] == "delete_element") {
                    let (dim, elem) = (op["dimension"].as_str().unwrap_or_default(), op["element"].as_str().unwrap_or_default());
                    eprintln!("derive: delete {dim}:{elem} rebuilds: marked writes {marked}, total with companion {}, holds {}",
                              self.total_with_companion(old, dim, elem), self.element_holds(old, dim, elem, true));
                }
            }
            d
        };
        // 8b.2: a type change's roundings too, from the base values at their old types.
        let retyping = writes.iter().any(|(_, w)| w.op_id == json!(crate::api::RETYPED)) || ops.iter().any(crate::compile::ledger::retypes);
        let growing = if rebuild_only() {
            writes.iter().any(|(_, w)| w.op_id == json!(crate::api::GROWN)) || !self.grown(ops).is_empty()
        } else {
            self.grows_cells(ops, old, writes)
        };
        let mut kept = writes.clone();
        if deleting || retyping || growing {
            kept.retain(|_, w| w.op_id != json!(crate::api::DELETED) && w.op_id != json!(crate::api::RETYPED) && w.op_id != json!(crate::api::GROWN));
        }
        let writes = &kept;
        let retyping = retyping || growing; // both rebuild from the base's inputs
        // G3: a total's kept values may have nowhere to go (its move undone): from the base and the writes.
        let keeping = writes.iter().any(|(_, w)| w.op_id == json!(crate::api::KEPT));
        // Dec 8 (api.py _replay): removes with keep sum make their cells from the base's each time
        let summing: Vec<&Value> = ops.iter().filter(|op| op["op"] == "remove_cube_dimension" && op["sum"] == json!(true)).collect();
        let mut summed = 0;
        let from_engine = from_engine && !deleting && !retyping && !keeping && summing.is_empty();
        // a sandbox's own engine holds what it brought back already (Dec 8)
        let back = back.filter(|_| !(from_engine && old.is_some()));
        let (side, moved, dropped, mv) = if self.needs_model(ops) || force {
            let t = std::time::Instant::now();
            let (runtime, meta, doc, export) = self.compile_ops_export(ops)?;
            phase("compile_ops", t);
            let mv = Move::new(old_model, &runtime);
            let (mut moved, dropped) = mv.writes(writes);
            // Dec 8 (load back directly): the numbers brought back go into the engine's inputs as
            // it is built, not into the sandbox's writes (69M at full size); text ones are writes.
            let mut extra: Vec<Vec<(Vec<u32>, i64)>> = vec![Vec::new(); runtime.cubes.len()];
            if let Some(b) = back {
                let mut texts = Vec::new();
                self.each_brought(&runtime, b, |k| moved.get(k).is_some() || crate::write::on_deleted(&meta, k), |c, coord, v| {
                    if matches!(v, crate::api::V::Text(_)) {
                        texts.push(((c, coord.to_vec()), crate::api::Write { value: Some(crate::write::v_in(v)?), op_id: json!(b.op_id) }));
                        return Ok(());
                    }
                    let to = Self::input_at(&runtime, &(c, coord.to_vec()));
                    let raw = raw_of(v, &runtime.cell_type(c, coord))?;
                    if raw != 0 {
                        extra[to.0].push((to.1, raw));
                        brought += 1;
                    }
                    Ok(())
                })?;
                brought_texts = texts.len();
                for (k, w) in texts {
                    moved.insert(k, w);
                }
            }
            if !summing.is_empty() {
                summed = self.sum_removed(&summing, &runtime, &meta, &moved, &mut extra)?;
            }
            if keeping {  // G3: a total's kept values go where it is a total again
                // Dec 6 (G4): not those on a total a later operation grows: the grow moves them on
                let grows: HashSet<(String, String)> = self.grown(ops).iter()
                    .map(|op| (normalise(op["dimension"].as_str().unwrap_or_default()), normalise(op["under"].as_str().unwrap_or_default()))).collect();
                let regrown = |k: &crate::api::CellKey| runtime.cubes[k.0].dims.iter().zip(&k.1).any(|(&d, &e)| {
                    let dim = &runtime.dims[d];
                    !dim.is_leaf[e as usize] && grows.contains(&(normalise(&dim.name), normalise(&dim.names[e as usize])))
                });
                moved.retain(|k, w| w.op_id != json!(crate::api::KEPT) || runtime.is_leaf_coord(k.0, &k.1) || regrown(k));
            }
            let t = std::time::Instant::now();
            // A rule that stets holds inputs in its cube's companion: the rebuild routes them there (4b.2c).
            let stets = runtime.cubes.iter().any(|c| c.rules.iter().any(|r| r.stet_ref.is_some()));
            let before = if from_engine && clear.is_none() && !rebuild_only() && !retyping && brought + brought_texts + summed == 0 { self.engine_export(old) } else { None };
            phase("engine_export", t);
            let t = std::time::Instant::now();
            // Rules that stet (Dec 6): derived too unless one of them changes (derive_side gives
            // the model back): only the rebuild routes inputs to and from the companions.
            let derived = match before {
                Some(before) => {
                    // Dec 6: new dimensions, dimensions of one element added to cubes or taken
                    // from them (restore_version's undo of such an add), and dimensions no cube
                    // keeps, and nothing else: every cell of those cubes keeps its value at the
                    // coordinate with or without that element (rules reading them pinned to it,
                    // or the pin taken back), so every rule's cells keep their values.
                    let name = |op: &Value, k: &str| normalise(op[k].as_str().unwrap_or_default());
                    let before_model = &self.eng(old).model;
                    let one_element = |m: &crate::model::Model, d: &str| m.dims.iter().any(|x| normalise(&x.name) == d && x.n() == 1);
                    let taken: HashSet<(String, String)> = ops.iter().filter(|op| op["op"] == "remove_cube_dimension")
                        .map(|op| (name(op, "cube"), name(op, "dimension"))).collect();
                    let same_values = !ops.is_empty() && ops.iter().all(|op| match op["op"].as_str().unwrap_or_default() {
                        "add_dimension" => true,
                        "add_cube_dimension" => one_element(&runtime, &name(op, "dimension")),
                        "remove_cube_dimension" => one_element(before_model, &name(op, "dimension")),
                        "delete_dimension" => {
                            // Every cube of the model before that has it (an attribute cube too)
                            // gives it up in these operations, a companion (#_input_C) with its cube.
                            let d = name(op, "dimension");
                            let gives_up = |ci: usize| taken.contains(&(normalise(&before_model.cubes[ci].name), d.clone()));
                            before_model.cubes.iter().enumerate().all(|(ci, c)| {
                                !c.dims.iter().any(|&x| normalise(&before_model.dims[x].name) == d) || gives_up(ci)
                                    || before_model.cubes.iter().position(|o| o.held == Some(ci)).is_some_and(gives_up)
                            })
                        }
                        _ => false,
                    });
                    self.derive_side(old, &mv, runtime, meta, doc, &before, &export, stets, same_values)?
                }
                None => Err((runtime, meta, doc)),
            };
            let side = match derived {
                Ok(side) => side,
                Err((runtime, meta, doc)) => {
                let tc = std::time::Instant::now();
                let mut cells = if from_engine {
                    mv.cells(self.input_cells(old)?, runtime.cubes.len())
                } else if retyping {
                    // Type changes work from the base's cells at the base's cube positions: with a
                    // cube added before others in the same sandbox they would be read against the
                    // wrong cube, so that is refused (Nov 29: the delete path below had this bug).
                    // A renamed cube keeps its place (Dec 5: a deleted cube moved out of its name).
                    let rn = crate::renames::Renames::of(ops);
                    if !self.meta.cubes.iter().zip(&meta.cubes).all(|(a, b)| normalise(&a.name) == normalise(&rn.cube(&b.name, true))) {
                        return Err(api_err("A cell type change cannot share a sandbox with changes that add cubes before existing ones (a new dimension's first attribute adds one).",
                                           vec![], "Commit the type change in a sandbox of its own, then make the other changes."));
                    }
                    let round = ops.iter().any(|op| crate::compile::ledger::retypes(op) && op["round"] == json!(true));
                    let clear = ops.iter().any(|op| crate::compile::ledger::retypes(op) && op["clear"] == json!(true));
                    let mut base = self.input_cells(None)?;
                    if growing {
                        self.grow_cells(ops, &mut base, &mut moved, &runtime, &meta)?;
                    }
                    self.retype_cells(&mut base, &mut moved, &runtime, &meta, round, clear)?;
                    Self::with_writes(base, &moved, &runtime)?
                } else {
                    // The base's cells taken to the new model's cubes first: a cube added before
                    // others (a new dimension's attribute cube) moves their positions (Nov 29).
                    Self::with_writes(Move::new(&self.eng(None).model, &runtime).cells(self.input_cells(None)?, runtime.cubes.len()), &moved, &runtime)?
                };
                if brought + summed > 0 {
                    // the cells brought back (and summed), over the base's (never over a write: those are taken)
                    for (c, e) in extra.into_iter().enumerate().filter(|(_, e)| !e.is_empty()) {
                        let mut all = std::mem::take(&mut cells[c]);
                        all.extend(e);
                        cells[c] = sorted_last(all);
                    }
                }
                phase("rebuild gather", tc);
                if deleting {
                    let t = std::time::Instant::now();
                    self.clear_deleted(&Move::new(&self.eng(None).model, &runtime), &meta, &mut cells, &mut moved)?;
                    phase("rebuild clear deleted", t);
                }
                self.build_side(runtime, meta, doc, cells, clear)?
                }
            };
            phase("side", t);
            // Dec 10: the export the next change in this sandbox compares against (engine_export)
            let mut side = side;
            side.export = Some(std::sync::Arc::new(export));
            (Some(side), moved, dropped, mv)
        } else if from_engine {
            (None, writes.clone(), Vec::new(), Move::same())
        } else {
            let mv = Move::new(old_model, &self.engine.model);
            let (moved, dropped) = mv.writes(writes);
            (None, moved, dropped, mv)
        };
        // borrowed, not copied (Dec 29: a copy of the whole document on every change in a sandbox)
        let define_doc = side.as_ref().and_then(|s| s.doc.as_ref());
        let define_rn = crate::renames::Renames::of(ops);
        let mut pools = self.copy_subsets();
        if let Some(s) = &side {
            for d in s.meta.dimensions.iter().skip(pools.len()) {
                pools.push(d.subsets.clone()); // a new dimension's subsets, as it compiled them
            }
        }
        let mut structure = Vec::new();
        let clean: Vec<Value> = ops.iter().map(without_was).collect();
        // what each op replaced, from a copy of the source; no copy with no ops (Dec 29: a direct
        // write's sandbox copied the whole document, 0.1 s of a one-cell write at 1M elements)
        let replaced = match self.source.as_ref().filter(|_| !clean.is_empty()) {
            Some(d) => apply_all(&mut d.clone(), &clean),
            None => vec![Value::Null; clean.len()],
        };
        for (mut op, was) in clean.into_iter().zip(replaced) {
            op["was"] = if is_subset_op(&op) { self.apply_structure_in(&mut pools, &op, define_doc, &define_rn)? } else { was };
            structure.push(op);
        }
        Ok(Built { side, subsets: pools, structure, writes: moved, dropped, mv, brought, brought_texts, summed })
    }

    /// 8b.2 (api.py _retype): base input cells moved from their stored scale under the base's
    /// types to that under `runtime`'s, and every value (base or written) with more decimals than
    /// its new fixed type refused, listed, or with `round` rounded half away from zero and
    /// written under RETYPED so the commit carries it.
    /// add_elements operations under an element that is a leaf (8b.2; api.py _grown), and
    /// move_element operations to one (Dec 5, G2), the latter with under set to their to.
    /// Dec 6 (G4): a leaf where the operation stands in the sandbox's sequence (Outlines follows
    /// each dimension's children through the operations before it, at a constant cost for each).
    pub(crate) fn grown(&self, ops: &[Value]) -> Vec<Value> {
        let mut outlines = Outlines::new(&self.engine.model, Some(self.base_meta()), self.source.as_ref(), ops);
        let mut out = Vec::new();
        for (i, op) in ops.iter().enumerate() {
            let cand = if op["op"] == "move_element" && op["to"].is_string() {
                let mut c = op.clone();
                c["under"] = op["to"].clone();
                Some(c)
            } else if op["op"] == "add_elements" && op["under"].is_string() {
                Some(op.clone())
            } else {
                None
            };
            if let Some(cand) = cand {
                if outlines.is_leaf(i, cand["dimension"].as_str().unwrap_or_default(), cand["under"].as_str().unwrap_or_default()) {
                    out.push(cand);
                }
            }
            outlines.step(op);
        }
        out
    }

    /// Dec 8 (the user: element adds should be fast when they touch nothing else): whether a
    /// leaf the operations make a total holds anything a grow must move or clear, as the
    /// sandbox holding `old` sees it: a number or text input of a model cube (attribute cubes
    /// keep their values on the element), in the engine the sandbox reads (the base's, or its
    /// own with its writes) or in its own text cells, or a grow's moves already made (GROWN
    /// writes). When none does, a grow changes nothing a plain add does not, and takes the
    /// same path: the sandbox's engine derived, no rule worked out again that did not change
    /// (a month given its first days: a whole rebuild, 30 s for the sales model, each time).
    /// Erring towards true only costs time: true takes the rebuild, as before.
    pub(crate) fn grows_cells(&self, ops: &[Value], old: Option<u32>, writes: &crate::api::Ordered<crate::api::Write>) -> bool {
        if writes.iter().any(|(_, w)| w.op_id == json!(crate::api::GROWN)) {
            return true;
        }
        let grown = self.grown(ops);
        if grown.is_empty() {
            return false;
        }
        grown.iter().any(|op| self.element_holds(old, op["dimension"].as_str().unwrap_or_default(), op["under"].as_str().unwrap_or_default(), false))
    }

    /// Dec 8: whether element `elem` of dimension `dim` holds anything as the sandbox holding
    /// `old` sees it: a number or text cell of a cube (of a model cube only unless `all_kinds`:
    /// attribute cubes too), in the engine the sandbox reads (the base's, or its own, with its
    /// writes), in its own text cells, or in the base's text cells. A name the model does not
    /// know holds nothing. Looked up through each cube's element index, not a scan.
    pub(crate) fn element_holds(&self, old: Option<u32>, dim: &str, elem: &str, all_kinds: bool) -> bool {
        // A sandbox behind the base takes the rebuild, as before: that works from the base as it
        // is now, the derive from the sandbox's engine as it branched (a revert's deletes after
        // other commits gave other totals, test_random_additions_match_reference[4]).
        if old.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o)).is_some_and(|s| s.base_version != self.version) {
            return true;
        }
        let side = old.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o)).and_then(|s| s.side);
        let engine = self.eng(old);
        let meta = match side {
            Some(id) => &self.sides[&id].meta,
            None => &self.meta,
        };
        let own_texts = old.and_then(|o| self.text.overlay(o));
        // Dec 11: the element through the engine's hashed names (a scan of every name, normalised,
        // per grown parent made load_dimension moves quadratic: 100K moves 2.4 -> 5.8 s).
        // NIISA_CHECK_HOLDS=1 compares it with the scan.
        let check = std::env::var("NIISA_CHECK_HOLDS").is_ok_and(|v| v == "1");
        let holds = |eng: &crate::engine::Engine<K>, kinds: &crate::meta::Meta,
                     cells: &dyn Fn(usize, &[Vec<bool>]) -> bool, texts: &dyn Fn(usize, &dyn Fn(&[u32]) -> bool) -> bool| -> bool {
            let model = &eng.model;
            let want = normalise(dim);
            let Some(d) = model.dims.iter().position(|x| normalise(&x.name) == want) else { return false };
            let found = eng.element_by_name(d, elem).map(|e| e as usize);
            if check {
                let scanned = model.dims[d].names.iter().position(|n| normalise(n) == normalise(elem));
                assert_eq!(found, scanned, "NIISA_CHECK_HOLDS: {dim}:{elem} hashed {found:?}, scanned {scanned:?}");
            }
            let Some(e) = found else { return false };
            (0..model.cubes.len()).any(|ci| {
                // Dec 9: an input companion holds model inputs too (those under a rule that stets).
                if !all_kinds && model.cubes[ci].held_of.is_none() && kinds.cubes.get(ci).is_none_or(|c| c.kind != "model") {
                    return false;
                }
                let at: Vec<usize> = model.cubes[ci].dims.iter().enumerate().filter(|(_, &x)| x == d).map(|(p, _)| p).collect();
                let held = at.iter().any(|&p| {
                    let keep: Vec<Vec<bool>> = model.cubes[ci].dims.iter().enumerate()
                        .map(|(q, &x)| if q == p { (0..model.dims[x].n()).map(|i| i == e).collect() } else { vec![true; model.dims[x].n()] }).collect();
                    cells(ci, &keep)
                }) || (!at.is_empty() && texts(ci, &|k: &[u32]| at.iter().any(|&p| k.get(p) == Some(&(e as u32)))));
                if held && std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                    eprintln!("derive: {dim}:{elem} held in cube {}", model.cubes[ci].name);
                }
                held
            })
        };
        // what the sandbox's engine holds there, its writes included (a side's inputs too)
        let seen = holds(engine, meta,
                         &|ci, keep| engine.cells_where(old, ci, keep).map_or(true, |c| !c.is_empty()),
                         &|ci, on| own_texts.as_ref().is_some_and(|o| o.get(ci).is_some_and(|m| m.iter().any(|(k, v)| v.is_some() && on(k)))));
        // the base's cells and text cells, at the base's numbers: a sandbox's own engine holds no
        // text, and was made from the base it branched from (a refresh brings in later commits)
        seen || holds(&self.engine, &self.meta, &|ci, keep| self.engine.cells_where(None, ci, keep).map_or(true, |c| !c.is_empty()),
                      &|ci, on| self.text.cells(None, ci).iter().any(|(k, _)| on(k)))
    }

    /// Dec 9 (step 3): the meta the sandbox holding `old` sees (its side's, or the base's).
    fn meta_seen(&self, old: Option<u32>) -> &crate::meta::Meta {
        match old.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o)).and_then(|s| s.side) {
            Some(id) => &self.sides[&id].meta,
            None => &self.meta,
        }
    }

    /// Dec 9 (step 3): whether any cube stores a cell at element `e` of dimension `d` (of the
    /// sandbox's engine), a zero included: a deleted element must hold none to keep the rules.
    fn stores_at(&self, old: Option<u32>, d: usize, e: u32) -> bool {
        let engine = self.eng(old);
        let model = &engine.model;
        (0..model.cubes.len()).any(|ci| model.cubes[ci].dims.iter().enumerate().filter(|(_, &x)| x == d).any(|(p, _)| {
            let keep: Vec<Vec<bool>> = model.cubes[ci].dims.iter().enumerate()
                .map(|(q, &x)| if q == p { (0..model.dims[x].n()).map(|i| i == e as usize).collect() } else { vec![true; model.dims[x].n()] }).collect();
            engine.stores_any(old, ci, &keep).unwrap_or(true)
        }))
    }

    /// Dec 8: as grows_cells, for deletes: whether a delete clears anything (DELETED writes made
    /// already, an attribute deleted, or an element deleted that holds a cell of any cube, an
    /// attribute value included, or a write). When none does, the delete takes the derive path.
    /// Dec 9: a total of a dimension of a cube with an input companion: a companion may keep an
    /// input at a total that was a leaf (element_holds looks at what sits under an element), so
    /// its delete takes the rebuild, which clears it.
    fn total_with_companion(&self, old: Option<u32>, dim: &str, elem: &str) -> bool {
        let model = &self.eng(old).model;
        let Some(d) = model.dims.iter().position(|x| normalise(&x.name) == normalise(dim)) else { return true };
        let Some(e) = model.dims[d].names.iter().position(|n| normalise(n) == normalise(elem)) else { return true };
        !model.dims[d].is_leaf[e] && model.cubes.iter().any(|c| c.held_of.is_some() && c.dims.contains(&d))
    }

    /// Dec 9: whether the sandbox wrote a cell at an element, a zero included (element_holds
    /// sees only non-zero values; the rebuild drops every write there).
    fn writes_at(&self, old: Option<u32>, dim: &str, elem: &str, writes: &crate::api::Ordered<crate::api::Write>) -> bool {
        let model = &self.eng(old).model;
        let Some(d) = model.dims.iter().position(|x| normalise(&x.name) == normalise(dim)) else { return true };
        let Some(e) = model.dims[d].names.iter().position(|n| normalise(n) == normalise(elem)) else { return true };
        writes.iter().any(|(k, _)| model.cubes.get(k.0).is_some_and(|c| c.dims.iter().enumerate().any(|(p, &x)| x == d && k.1.get(p) == Some(&(e as u32)))))
    }

    pub(crate) fn deletes_cells(&self, ops: &[Value], old: Option<u32>, writes: &crate::api::Ordered<crate::api::Write>) -> bool {
        if writes.iter().any(|(_, w)| w.op_id == json!(crate::api::DELETED)) {
            return true;
        }
        ops.iter().any(|op| match op["op"].as_str().unwrap_or_default() {
            "delete_attribute" => true,
            "delete_element" => {
                let (dim, elem) = (op["dimension"].as_str().unwrap_or_default(), op["element"].as_str().unwrap_or_default());
                self.total_with_companion(old, dim, elem) || self.writes_at(old, dim, elem, writes) || self.element_holds(old, dim, elem, true)
            }
            _ => false,
        })
    }

    /// 8b.2 (api.py _grow): inputs on a leaf that add_elements makes a total, numbers and text:
    /// refused, the cells listed, unless the operation moves them to one of its new children
    /// (move_to) or clears them (clear); each move or clear is written under GROWN.
    /// Dec 5 (G2, move_element's move_to names an element that may hold cells already): where the
    /// child holds a committed value the move is refused, the cells listed, never added or
    /// overwritten; where this sandbox wrote the child, that write came after the move (the call
    /// refuses move_to over earlier writes) and stays, and the leaf's input there is cleared.
    fn grow_cells(&self, ops: &[Value], cells: &mut [Vec<(Vec<u32>, i64)>], moved: &mut crate::api::Ordered<crate::api::Write>,
                  runtime: &crate::model::Model, meta: &crate::meta::Meta) -> Res<()> {
        use crate::api::{In, Write};
        let base = &self.engine.model;
        let grown_op = json!(crate::api::GROWN);
        let mut refused: Vec<String> = Vec::new();
        let mut taken: Vec<String> = Vec::new();
        let mut taker = String::new();
        let grown = self.grown(ops);
        if grown.is_empty() {
            return Ok(());
        }
        // Made once, not for each leaf (batched adds: a load grows 1,000s of leaves): each
        // dimension's names, and for each cube and dimension the cells, text cells and writes on
        // each element. Cells taken off are marked and removed at the end.
        let mut index: HashMap<usize, HashMap<String, u32>> = HashMap::new();
        type Buckets<T> = HashMap<(usize, usize), HashMap<u32, Vec<T>>>;
        let mut on_cells: Buckets<usize> = HashMap::new();
        let mut on_text: Buckets<(Vec<u32>, u32)> = HashMap::new();
        let mut on_moved: Buckets<Vec<u32>> = HashMap::new();
        let mut gone: Vec<HashSet<Vec<u32>>> = vec![HashSet::new(); cells.len()];
        for op in &grown {
            let Some(d) = runtime.dims.iter().position(|x| normalise(&x.name) == normalise(op["dimension"].as_str().unwrap_or_default())) else { continue };
            let ix = index.entry(d).or_insert_with(|| name_index(&runtime.dims[d].names));
            let find = |name: &Value| ix.get(&normalise(name.as_str().unwrap_or_default())).copied();
            let Some(leaf) = find(&op["under"]) else { continue };
            let child = find(&op["move_to"]);
            for ci in 0..runtime.cubes.len() {
                let at: Vec<usize> = runtime.cubes[ci].dims.iter().enumerate().filter(|(_, &x)| x == d).map(|(p, _)| p).collect();
                if at.is_empty() || ci >= cells.len() || meta.cubes.get(ci).is_none_or(|c| c.kind != "model") {
                    continue;
                }
                let on = |k: &[u32]| at.iter().any(|&p| k[p] == leaf);
                let bucket = |keys: &mut dyn Iterator<Item = (usize, &[u32])>| {
                    let mut m: HashMap<u32, Vec<usize>> = HashMap::new();
                    for (i, k) in keys {
                        let mut seen: Vec<u32> = Vec::with_capacity(at.len());
                        for &p in &at {
                            if !seen.contains(&k[p]) {
                                seen.push(k[p]);
                                m.entry(k[p]).or_default().push(i);
                            }
                        }
                    }
                    m
                };
                let cell_ix = on_cells.entry((ci, d)).or_insert_with(|| bucket(&mut cells[ci].iter().enumerate().map(|(i, (k, _))| (i, k.as_slice()))));
                // The leaf's inputs as the sandbox sees them: written ones, else the base's.
                let mut values: std::collections::BTreeMap<Vec<u32>, Option<In>> = std::collections::BTreeMap::new();
                for &i in cell_ix.get(&leaf).into_iter().flatten() {
                    let (k, raw) = &cells[ci][i];
                    if gone[ci].contains(k) {
                        continue;
                    }
                    let s = base.store_scale(ci, k);
                    let t = base.cell_type(ci, k);
                    let text = crate::num::Fixed(*raw as i128 / crate::num::pow10(s - t.scale.min(s)), t.scale.min(s)).to_string();
                    values.insert(k.clone(), match crate::dec::Dec::parse(&text) { Some(crate::dec::Parsed::Finite(x)) => Some(In::Num(x)), _ => None });
                }
                if ci < base.cubes.len() {
                    let text_ix = on_text.entry((ci, d)).or_insert_with(|| {
                        let all: Vec<(Vec<u32>, u32)> = self.text.cells(None, ci).into_iter().filter(|(k, _)| base.cell_type(ci, k).text).collect();
                        let by = bucket(&mut all.iter().enumerate().map(|(i, (k, _))| (i, k.as_slice())));
                        by.into_iter().map(|(e, is)| (e, is.into_iter().map(|i| all[i].clone()).collect())).collect()
                    });
                    for (k, id) in text_ix.get(&leaf).into_iter().flatten() {
                        values.insert(k.clone(), Some(In::Text(*id)));
                    }
                }
                let base_has: HashSet<Vec<u32>> = values.keys().cloned().collect();
                let moved_ix = on_moved.entry((ci, d)).or_insert_with(|| {
                    let keys: Vec<Vec<u32>> = moved.iter().filter(|(k, _)| k.0 == ci).map(|(k, _)| k.1.clone()).collect();
                    let by = bucket(&mut keys.iter().enumerate().map(|(i, k)| (i, k.as_slice())));
                    by.into_iter().map(|(e, is)| (e, is.into_iter().map(|i| keys[i].clone()).collect())).collect()
                });
                // Dec 6: a value this sandbox wrote (or kept, G3) goes on as its write, under its
                // op_id, so a later replay keeps it; GROWN ones are worked out again each time
                let mut origin: HashMap<Vec<u32>, Value> = HashMap::new();
                for k in moved_ix.get(&leaf).into_iter().flatten() {
                    if let Some(w) = moved.get(&(ci, k.clone())) {
                        if on(k) {
                            values.insert(k.clone(), w.value.clone());
                            if w.op_id != grown_op && w.value.is_some() {
                                origin.insert(k.clone(), w.op_id.clone());
                            } else {
                                origin.remove(k);
                            }
                        }
                    }
                }
                let label = |k: &[u32]| -> String {
                    let names: Vec<String> = k.iter().enumerate().map(|(p, &e)| runtime.dims[runtime.cubes[ci].dims[p]].names[e as usize].clone()).collect();
                    format!("{}: {}", runtime.cubes[ci].name, names.join(", "))
                };
                for (k, v) in values {
                    let Some(v) = v else { continue };
                    if child.is_none() && op["clear"] != json!(true) {
                        let names: Vec<String> = k.iter().enumerate().map(|(p, &e)| runtime.dims[runtime.cubes[ci].dims[p]].names[e as usize].clone()).collect();
                        refused.push(format!("{}: {}", runtime.cubes[ci].name, names.join(", ")));
                        continue;
                    }
                    gone[ci].insert(k.clone());
                    if base_has.contains(&k) {
                        moved.insert((ci, k.clone()), Write { value: None, op_id: grown_op.clone() });
                    } else {
                        moved.retain(|x, _| !(x.0 == ci && x.1 == k));
                    }
                    if let Some(c) = child {
                        let to: Vec<u32> = k.iter().enumerate().map(|(p, &e)| if at.contains(&p) && e == leaf { c } else { e }).collect();
                        match moved.get(&(ci, to.clone())) {
                            Some(w) if w.op_id != grown_op => continue, // this sandbox's later write to the child stays
                            Some(w) if w.value.is_some() => {
                                taken.push(label(&to));
                                if taker.is_empty() {
                                    taker = op["move_to"].as_str().unwrap_or_default().to_string();
                                }
                                continue;
                            }
                            Some(_) => {}
                            None => {
                                let held = cell_ix.get(&c).into_iter().flatten().any(|&i| cells[ci][i].0 == to && !gone[ci].contains(&to))
                                    || (ci < base.cubes.len() && !gone[ci].contains(&to)
                                        && on_text.get(&(ci, d)).and_then(|t| t.get(&c)).into_iter().flatten().any(|(x, _)| *x == to));
                                if held {
                                    taken.push(label(&to));
                                    if taker.is_empty() {
                                        taker = op["move_to"].as_str().unwrap_or_default().to_string();
                                    }
                                    continue;
                                }
                            }
                        }
                        // a later grow in this dimension (G4: the child grows in turn) finds it there
                        if let Some(m) = on_moved.get_mut(&(ci, d)) {
                            m.entry(c).or_default().push(to.clone());
                        }
                        moved.insert((ci, to), Write { value: Some(v), op_id: origin.get(&k).cloned().unwrap_or_else(|| grown_op.clone()) });
                    }
                }
            }
        }
        for (ci, g) in gone.iter().enumerate() {
            if !g.is_empty() {
                cells[ci].retain(|(x, _)| !g.contains(x));
            }
        }
        if !taken.is_empty() {
            let n = taken.len();
            return Err(structure_err(format!("'{taker}' already holds {n} value{} where the leaf's inputs would go; they are not added together or overwritten.", if n == 1 { "" } else { "s" }),
                                     taken.into_iter().take(10).collect(),
                                     format!("Clear those cells of '{taker}' first (commit that), or pass clear: true instead of move_to to clear the leaf's inputs.")));
        }
        if !refused.is_empty() {
            let n = refused.len();
            return Err(structure_err(format!("The leaf becoming a total holds {n} input{}, and a total cannot hold input.", if n == 1 { "" } else { "s" }),
                                     refused.into_iter().take(10).collect(), "Pass move_to (a new child under it, a leaf) to move them there, or clear: true to clear them."));
        }
        Ok(())
    }

    fn retype_cells(&self, cells: &mut [Vec<(Vec<u32>, i64)>], moved: &mut crate::api::Ordered<crate::api::Write>,
                    runtime: &crate::model::Model, meta: &crate::meta::Meta, round: bool, clear: bool) -> Res<()> {
        use crate::api::In;
        use crate::num::{pow10, Fixed};
        let base = &self.engine.model;
        let model_cube = |ci: usize| meta.cubes.get(ci).is_some_and(|c| c.kind == "model");
        let tname = |t: crate::model::NType| if t.text { "text".to_string() } else if t.float { "float".to_string() } else { format!("fixed({})", t.scale) };
        let inside = |ci: usize, k: &[u32]| ci < base.cubes.len() && k.iter().enumerate().all(|(p, &e)| (e as usize) < base.dim(ci, p).n());
        // Half away from zero: v / 10^drop.
        let away = |v: i128, drop: u32| -> i128 {
            let p = pow10(drop);
            let (q, r) = (v / p, v % p);
            if 2 * r.abs() >= p { q + v.signum() } else { q }
        };
        let names = |ci: usize, k: &[u32]| -> String {
            let n: Vec<String> = k.iter().enumerate().map(|(p, &e)| meta.dimensions[meta.cubes[ci].dims[p]].elements[e as usize].name.clone()).collect();
            format!("{}: {}", meta.cubes[ci].name, n.join(", "))
        };
        let mut refused: Vec<(usize, Vec<u32>, String)> = Vec::new();
        let mut not_numbers: Vec<(usize, Vec<u32>, String)> = Vec::new();
        let mut out: Vec<(crate::api::CellKey, Option<In>)> = Vec::new();
        let num = |text: &str| -> Option<crate::dec::Dec> {
            match crate::dec::Dec::parse(text) { Some(crate::dec::Parsed::Finite(d)) => Some(d), _ => None }
        };
        // A number (exact decimal text) under a fixed or float type: Ok(text to write, stored raw) or Err(refused).
        let fit = |text: &str, t: crate::model::NType, s: u32| -> Result<(String, i64), ()> {
            let decimals = text.split_once('.').map_or(0, |(_, f)| f.trim_end_matches('0').len() as u32);
            let (mut v, mut d) = (crate::num::parse_scaled(text, decimals).map_err(|_| ())?, decimals);
            if !t.float && decimals > t.scale {
                if !round {
                    return Err(());
                }
                v = away(v, decimals - t.scale);
                d = t.scale;
            }
            let shown = if t.float { text.to_string() } else { Fixed(if d <= t.scale { v * pow10(t.scale - d) } else { v / pow10(d - t.scale) }, t.scale).to_string() };
            let raw = if s >= d { v * pow10(s - d) } else { v / pow10(d - s) };
            Ok((shown, i64::try_from(raw).map_err(|_| ())?))
        };
        // Base numbers: rescaled, rounded, or become text.
        for (ci, list) in cells.iter_mut().enumerate() {
            if ci >= runtime.cubes.len() {
                continue;
            }
            let mut keep = Vec::with_capacity(list.len());
            for (k, raw) in std::mem::take(list) {
                let (old_t, new_t) = (base.cell_type(ci, &k), runtime.cell_type(ci, &k));
                let own = moved.get(&(ci, k.clone())).is_some();
                if !model_cube(ci) || own || old_t.text {
                    keep.push((k, raw));
                    continue;
                }
                let old_s = base.store_scale(ci, &k);
                let text = Fixed(raw as i128 / pow10(old_s - old_t.scale.min(old_s)), old_t.scale.min(old_s)).to_string();
                if new_t.text {
                    out.push(((ci, k), Some(In::Text(crate::text::intern(&text)))));
                    continue;
                }
                let changed = old_t.float != new_t.float || old_t.scale != new_t.scale;
                let exact = Fixed(raw as i128, old_s).to_string();
                match fit(&exact, new_t, runtime.store_scale(ci, &k)) {
                    Err(()) => {
                        refused.push((ci, k.clone(), format!("{text} ({})", tname(new_t))));
                        keep.push((k, raw));
                    }
                    Ok((shown, new_raw)) => {
                        let rounded = !new_t.float && exact.split_once('.').map_or(0, |(_, f)| f.trim_end_matches('0').len() as u32) > new_t.scale;
                        if rounded || changed {
                            out.push(((ci, k.clone()), Some(In::Num(num(&shown).unwrap()))));
                        }
                        keep.push((k, new_raw));
                    }
                }
            }
            *list = keep;
        }
        // Base text that becomes a number.
        for ci in 0..runtime.cubes.len().min(base.cubes.len()) {
            if !model_cube(ci) {
                continue;
            }
            for (k, id) in self.text.cells(None, ci) {
                if !inside(ci, &k) || !base.cell_type(ci, &k).text || moved.get(&(ci, k.clone())).is_some() {
                    continue;
                }
                let t = runtime.cell_type(ci, &k);
                if t.text {
                    continue;
                }
                let text = crate::text::get(id).to_string();
                match num(&text.trim().replace(',', "")) {
                    None if clear => out.push(((ci, k), None)),
                    None => not_numbers.push((ci, k, format!("{} ({})", crate::write::py_repr(&json!(text)), tname(t)))),
                    Some(d) => match fit(&d.plain(), t, runtime.store_scale(ci, &k)) {
                        Err(()) => refused.push((ci, k, format!("{} ({})", d.to_py_string(), tname(t)))),
                        Ok((shown, raw)) => {
                            cells[ci].push((k.clone(), raw));
                            out.push(((ci, k), Some(In::Num(num(&shown).unwrap()))));
                        }
                    },
                }
            }
            cells[ci].sort();
        }
        // Values written in the sandbox, under their new types.
        for (key, w) in moved.iter() {
            if !model_cube(key.0) {
                continue;
            }
            let t = runtime.cell_type(key.0, &key.1);
            match &w.value {
                Some(In::Num(d)) if t.text => {
                    let old_t = if inside(key.0, &key.1) { base.cell_type(key.0, &key.1) } else { t };
                    let text = if old_t.float || old_t.text { d.plain() } else {
                        let p = d.plain();
                        let dec = p.split_once('.').map_or(0, |(_, f)| f.len() as u32);
                        Fixed(crate::num::parse_scaled(&p, dec.max(old_t.scale)).map_err(internal_err)? / pow10(dec.max(old_t.scale) - old_t.scale), old_t.scale).to_string()
                    };
                    out.push((key.clone(), Some(In::Text(crate::text::intern(&text)))));
                }
                Some(In::Num(d)) if !t.float => {
                    let decimals = d.plain().split_once('.').map_or(0, |(_, f)| f.trim_end_matches('0').len() as u32);
                    if decimals > t.scale {
                        match fit(&d.plain(), t, 0) {
                            Err(()) => refused.push((key.0, key.1.clone(), format!("{} ({})", d.to_py_string(), tname(t)))),
                            Ok((shown, _)) => out.push((key.clone(), Some(In::Num(num(&shown).unwrap())))),
                        }
                    }
                }
                Some(In::Text(id)) if !t.text => {
                    let text = crate::text::get(*id).to_string();
                    match num(&text.trim().replace(',', "")) {
                        None if clear => out.push((key.clone(), None)),
                        None => not_numbers.push((key.0, key.1.clone(), format!("{} ({})", crate::write::py_repr(&json!(text)), tname(t)))),
                        Some(d) => match fit(&d.plain(), t, 0) {
                            Err(()) => refused.push((key.0, key.1.clone(), format!("{} ({})", d.to_py_string(), tname(t)))),
                            Ok((shown, _)) => out.push((key.clone(), Some(In::Num(num(&shown).unwrap())))),
                        },
                    }
                }
                _ => {}
            }
        }
        let fail = |mut list: Vec<(usize, Vec<u32>, String)>, what: &str, suggestion: &str| -> ApiError {
            list.sort_by(|a, b| (a.0, &a.1).cmp(&(b.0, &b.1)));
            let n = list.len();
            let shown = list.iter().take(10).map(|(ci, k, v)| format!("{} = {v}", names(*ci, k))).collect();
            structure_err(format!("{n} cell{} hold{} {what}.", if n == 1 { "" } else { "s" }, if n == 1 { "s" } else { "" }), shown, suggestion)
        };
        if !not_numbers.is_empty() {
            return Err(fail(not_numbers, "text that is not a number", "Pass clear: true to clear them, or write numbers there first."));
        }
        if !refused.is_empty() {
            return Err(fail(refused, "more decimals than the new type allows",
                            "Pass round: true to round them to the new type (half away from zero), or choose a type with more decimals."));
        }
        out.sort_by(|a, b| a.0.cmp(&b.0));
        for (key, value) in out {
            moved.insert(key, crate::api::Write { value, op_id: json!(crate::api::RETYPED) });
        }
        Ok(())
    }

    /// 8b (api.py _replay): cells of deleted elements out of `cells`, and a clear in `writes`
    /// for each the base holds (numbers and text), in cube order then coordinate order.
    /// `mv` takes the base's cells to the new model's cubes (built from the base engine's model,
    /// whose cells these are): a structure change can add cubes before others (a new
    /// dimension's attribute cube before the companions of cubes whose rules stet), so a cube's
    /// position may differ (Nov 29: the base's cells were read by position here, and a companion's
    /// cells met the new attribute cube).
    fn clear_deleted(&self, mv: &Move, meta: &crate::meta::Meta, cells: &mut [Vec<(Vec<u32>, i64)>], writes: &mut crate::api::Ordered<crate::api::Write>) -> Res<()> {
        let gone: Vec<Vec<bool>> = meta.dimensions.iter().map(|d| d.elements.iter().map(|e| e.deleted).collect()).collect();
        // Dec 10: the base's inputs at deleted elements found through each cube's element index
        // (a second copy of every base cell, 87M at full size, made this the delete's peak)
        let base = match self.base_inputs_at_deleted(mv, meta, &gone) {
            Some(b) => {
                // NIISA_CHECK_CLEARS=1 (tests): the same cells as every base cell gives
                if std::env::var("NIISA_CHECK_CLEARS").is_ok_and(|v| v == "1") {
                    let all = mv.cells(self.input_cells(None)?, meta.cubes.len());
                    for ci in 0..meta.cubes.len() {
                        let hit = |k: &[u32]| k.iter().enumerate().any(|(p, &e)| gone[meta.cubes[ci].dims[p]].get(e as usize).copied().unwrap_or(false));
                        let mut want: Vec<&(Vec<u32>, i64)> = all.get(ci).into_iter().flatten().filter(|(k, _)| hit(k)).collect();
                        let mut got: Vec<&(Vec<u32>, i64)> = b.get(ci).into_iter().flatten().collect();
                        want.sort();
                        got.sort();
                        assert_eq!(want, got, "clear_deleted: cube {} differs", meta.cubes[ci].name);
                    }
                }
                b
            }
            None => mv.cells(self.input_cells(None)?, meta.cubes.len()),
        };
        let mut texts: Vec<Vec<Vec<u32>>> = vec![Vec::new(); meta.cubes.len()];
        for old in 0..self.meta.cubes.len() {
            for (k, _) in self.text.cells(None, old) {
                if let Some((c, k)) = mv.key(&(old, k)) {
                    if let Some(t) = texts.get_mut(c) {
                        t.push(k);
                    }
                }
            }
        }
        let hit = |ci: usize, k: &[u32]| meta.cubes.get(ci).is_some_and(|c| k.iter().enumerate().any(|(p, &e)| gone[c.dims[p]].get(e as usize).copied().unwrap_or(false)));
        let mut cleared: Vec<crate::api::CellKey> = Vec::new();
        let mut from_writes: Vec<crate::api::CellKey> = Vec::new();
        for (ci, list) in cells.iter_mut().enumerate() {
            if !meta.cubes.get(ci).is_some_and(|c| c.dims.iter().any(|&d| gone[d].iter().any(|&x| x))) {
                continue;
            }
            let mut keys: std::collections::BTreeSet<Vec<u32>> = std::collections::BTreeSet::new();
            for (k, _) in base.get(ci).into_iter().flatten().filter(|(k, _)| hit(ci, k)) {
                keys.insert(k.clone());
            }
            for k in texts[ci].iter().filter(|k| hit(ci, k)) {
                keys.insert(k.clone());
            }
            list.retain(|(k, _)| !hit(ci, k));
            cleared.extend(keys.into_iter().map(|k| (ci, k)));
        }
        let base_set: std::collections::HashSet<&crate::api::CellKey> = cleared.iter().collect();
        for (k, _) in writes.iter() {
            if hit(k.0, &k.1) && !base_set.contains(k) {
                from_writes.push(k.clone());
            }
        }
        writes.retain(|k, _| !from_writes.contains(k));
        for k in cleared {
            writes.insert(k, crate::api::Write { value: None, op_id: json!(crate::api::DELETED) });
        }
        Ok(())
    }

    /// Dec 10: the base's input cells at elements `gone` marks (per dimension of `meta`), at the
    /// new model's cubes and numbers, read a cell at a time (no copy of every cell: 87M at full
    /// size made the second one this delete's peak).
    fn base_inputs_at_deleted(&self, mv: &Move, meta: &crate::meta::Meta, gone: &[Vec<bool>]) -> Option<Vec<Vec<(Vec<u32>, i64)>>> {
        let model = &self.engine.model;
        let hit = |ci: usize, k: &[u32]| meta.cubes.get(ci).is_some_and(|c| k.iter().enumerate().any(|(p, &e)| {
            c.dims.get(p).and_then(|&d| gone.get(d)).and_then(|g| g.get(e as usize)).copied().unwrap_or(false)
        }));
        let mut out: Vec<Vec<(Vec<u32>, i64)>> = vec![Vec::new(); meta.cubes.len()];
        for ci in 0..model.cubes.len() {
            // only cubes that keep a dimension with a deleted element
            let Some(to) = mv.cube_of(ci) else { continue };
            if !meta.cubes.get(to).is_some_and(|c| c.dims.iter().any(|&d| gone.get(d).is_some_and(|g| g.iter().any(|&x| x)))) {
                continue;
            }
            // each cell taken to the new model's numbers (by name, as mv.cells), kept at a deleted element
            let at = |c: &[u32]| mv.key(&(ci, c.to_vec())).is_some_and(|(t, k)| hit(t, &k));
            for (c, v) in self.engine.base_cells_if(ci, &at) {
                // the leaf store also holds the cells rules calculate: inputs are the rest (input_cells)
                if model.cubes[ci].rules.is_empty() || model.winning(ci, &c, true).is_none() {
                    if let Some((t, k)) = mv.key(&(ci, c)) {
                        if let Some(list) = out.get_mut(t) {
                            list.push((k, v));
                        }
                    }
                }
            }
        }
        Some(out)
    }

    /// The cubes (export_cubes) of the model the engine holding `overlay` was built from, compiled again from its
    /// document with the base's ledger (8a.5: which rules changed).
    /// None when that engine has no document (an old base kept for a sandbox branched before a
    /// commit): such a sandbox takes the rebuild path.
    /// Dec 25: shared, not copied (the kept export was copied whole each change, 0.24 s at 1M elements).
    fn engine_export(&self, overlay: Option<u32>) -> Option<std::sync::Arc<Value>> {
        let sb = overlay.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o));
        if sb.is_some_and(|s| s.base_version != self.version) {
            return None; // branched before a commit: its document predates the base's ledger
        }
        let side = sb.and_then(|s| s.side);
        // Dec 10: a sandbox's engine keeps the export it was compiled with; the base's is kept
        // until the next commit (its document and ledger change only with one)
        let kept = match side {
            Some(id) => self.sides[&id].export.clone(),
            None => self.compiled.exports.lock().unwrap().get(&(None, self.version)).cloned(),
        };
        if let Some(v) = kept.as_ref().filter(|_| std::env::var_os("NIISA_CHECK_EXPORT").is_none()) {
            return Some(v.clone());
        }
        let doc = match side {
            Some(id) => self.sides[&id].doc.as_ref(),
            None => self.source.as_ref(),
        }?;
        let export = match side {
            Some(id) => {
                let rn = self.side_renames(&self.sides[&id].engine.model);
                crate::compile::export_cubes(&crate::compile::parse_model_with(doc, Some(&rn.ledger(&self.base_ledger()))).ok()?)
            }
            None => crate::compile::export_cubes(&*self.base_parsed(doc, &self.base_ledger()).ok()?), // Dec 11: the kept parse
        };
        if let Some(v) = &kept {
            assert_eq!(**v, export, "NIISA_CHECK_EXPORT: the kept export differs from the document's");
        }
        if side.is_none() {
            let export = std::sync::Arc::new(export);
            let mut all = self.compiled.exports.lock().unwrap();
            all.retain(|k, _| k.1 == self.version);
            all.insert((None, self.version), export.clone());
            return Some(export);
        }
        Some(std::sync::Arc::new(export))
    }

    /// The incremental path (stage plan 8a.5): a sandbox's Side for a changed model from the
    /// cells it sees now, moved to the new ids by name. Rule cells of rules that did not change,
    /// and read nothing that did, are kept; the other rules are calculated again. The same
    /// engine as `build_side` over the sandbox's inputs, without recalculating every rule.
    /// With rules that stet (`stets`), only while every one of them, before and after, is the same
    /// rule and not calculated again: their inputs are held in the companions (#_input_C), which
    /// move over like any cube; else the model is given back for the rebuild, which routes inputs
    /// to and from the companions.
    #[allow(clippy::type_complexity)]
    pub(crate) fn derive_side(&self, old: Option<u32>, mv: &Move, runtime: crate::model::Model, meta: crate::meta::Meta, doc: Value,
                              before: &Value, export: &Value, stets: bool, same_values: bool)
                              -> Res<Result<crate::api::Side<K>, (crate::model::Model, crate::meta::Meta, Value)>> {
        let engine = self.eng(old);
        let remap = |c: usize, coord: &mut [u32]| mv.coord_into(c, coord);
        // Cubes that lose cells (an addition taken back): what reads them is calculated again.
        let t = std::time::Instant::now();
        let mut dropped = vec![false; runtime.cubes.len()];
        if !mv.is_same() {
            for (ci, gone) in engine.drops(old, &remap).into_iter().enumerate() {
                if let Some(to) = mv.cube_of(ci) {
                    dropped[to] = gone;
                }
            }
        }
        // Dec 10: per dimension, whether a rule's lookup by name can find another element now: an
        // element kept by number has another name (a rename, or a delete giving its name up)
        // that a text cell the lookups read names, old or new (Engine::lookups_name); a dimension
        // the old model has under no name of its own, or a change that numbers elements again,
        // may have changed any name.
        let renamed: Vec<bool> = runtime.dims.iter().map(|dim| {
            let Some(od) = engine.model.dims.iter().position(|o| o.name == dim.name).filter(|_| mv.is_same()) else { return true };
            let names: HashSet<String> = engine.model.dims[od].names.iter().zip(&dim.names).filter(|(a, b)| normalise(a) != normalise(b))
                .flat_map(|(a, b)| [normalise(a), normalise(b)]).collect();
            let mut mark = vec![false; engine.model.dims.len()];
            mark[od] = true;
            !names.is_empty() && engine.lookups_name(&mark, &names)
        }).collect();
        // `same_values`: the change only adds one-element dimensions to cubes (replay_ops).
        // Dec 9 (step 2b): a change that only adds elements holding nothing: the rules that
        // change only there keep their cells; the full set (`full`) if one gives them a value.
        // Dec 9 (step 3): and elements taken away that hold nothing (the others after them
        // numbered again), compared through the numbering.
        let ch = if same_values || rebuild_only() || dropped.iter().any(|&d| d) || no_new_only() {
            None
        } else {
            // elements the change deletes (they keep their numbers, marked deleted in the meta)
            let was = self.meta_seen(old);
            let gone: Vec<Vec<bool>> = runtime.dims.iter().enumerate().map(|(d, dim)| (0..dim.n()).map(|e| {
                meta.dimensions.get(d).and_then(|m| m.elements.get(e)).is_some_and(|x| x.deleted)
                    && was.dimensions.get(d).and_then(|m| m.elements.get(e)).is_some_and(|x| !x.deleted)
            }).collect()).collect();
            let ch = element_changes(&engine.model, &runtime, mv, &gone);
            if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                if let Some(c) = &ch {
                    let name = |&(d, e): &(usize, u32)| format!("{}:{}", engine.model.dims[d].name, engine.model.dims[d].names[e as usize]);
                    eprintln!("derive: elements grown {:?} gone {:?}", c.grown.iter().map(name).collect::<Vec<_>>(), c.gone.iter().map(name).collect::<Vec<_>>());
                }
            }
            ch.filter(|ch| ch.grown.iter().chain(&ch.gone).all(|&(d, e)| {
                !self.element_holds(old, &engine.model.dims[d].name, &engine.model.dims[d].names[e as usize], true)
            }) && ch.gone.iter().all(|&(d, e)| !self.stores_at(old, d, e)))
        };
        let xs: Option<Vec<Vec<bool>>> = ch.as_ref().map(|c| c.xs.clone());
        let (mut dirty, new_only) = if same_values && !dropped.iter().any(|&d| d) {
            let none: Vec<Vec<bool>> = runtime.cubes.iter().map(|c| vec![false; c.rules.len()]).collect();
            (none.clone(), none)
        } else {
            dirty_rules_new(before, export, &runtime, &engine.model, mv.is_same(), &dropped, ch.as_ref(), &renamed)
        };
        let new_only_any = new_only.iter().flatten().any(|&x| x);
        let full = new_only_any.then(|| dirty_rules(before, export, &runtime, &engine.model, mv.is_same(), &dropped, &renamed));
        let same_rule: Vec<Vec<Option<usize>>> = engine.model.cubes.iter().enumerate().map(|(ci, c)| {
            c.rules.iter().map(|r| mv.cube_of(ci).and_then(|to| runtime.cubes[to].rules.iter().position(|x| x.name == r.name))).collect()
        }).collect();
        phase("dirty", t);
        let stet_changes = |dirty: &[Vec<bool>], runtime: &crate::model::Model| {
            let now = runtime.cubes.iter().enumerate()
                .any(|(ci, c)| c.rules.iter().enumerate().any(|(ri, r)| r.stet_ref.is_some() && dirty[ci][ri]));
            let was = engine.model.cubes.iter().enumerate().any(|(ci, c)| c.rules.iter().enumerate().any(|(ri, r)| {
                r.stet_ref.is_some() && same_rule[ci][ri].zip(mv.cube_of(ci)).is_none_or(|(nr, to)| dirty[to][nr] || runtime.cubes[to].rules[nr].stet_ref.is_none())
            }));
            now || was
        };
        let held_moved = engine.model.cubes.iter().enumerate()
            .any(|(ci, c)| c.held.is_some_and(|h| mv.cube_of(h).zip(mv.cube_of(ci)).is_none_or(|(nh, to)| runtime.cubes[to].held != Some(nh))));
        // Dec 9: rules that stet calculated again stay on the derive while every input their
        // companions hold stays under them (an element added or taken away): the rebuild only
        // when inputs would move between a cube and its companion.
        let stet_rebuild = |dirty: &[Vec<bool>], runtime: &crate::model::Model| {
            stets && (held_moved || (stet_changes(dirty, runtime) && (rebuild_only() || !engine.companions_stay(old, runtime, &remap))))
        };
        if stet_rebuild(&dirty, &runtime) {
            if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                eprintln!("derive: a rule that stets changes: rebuild");
            }
            return Ok(Err((runtime, meta, doc)));
        }
        if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
            let (d, n) = dirty.iter().flatten().fold((0, 0), |(d, n), &x| (d + x as usize, n + 1));
            eprintln!("derive: {d}/{n} rules dirty");
            eprintln!("move: same {}; dims moved {:?}; cubes moved {:?}", mv.is_same(), mv.dims_moved(), mv.cubes_moved());
        }
        let t = std::time::Instant::now();
        let names: Vec<Vec<String>> = runtime.cubes.iter().map(|c| c.rules.iter().map(|r| r.name.clone()).collect()).collect();
        let keeps_ids: Vec<Option<usize>> = (0..engine.model.cubes.len()).map(|ci| mv.keeps_ids(ci)).collect();
        // Dec 8: a change that leaves every cube's cells where they are (a rule saved or deleted):
        // the new engine gets the text cells before it works out its rules, as fed afterwards
        // (the base's, or the sandbox's own), so no rule reading text is worked out twice (a rule
        // delete in the sales model: most of its 11 to 18 s, every stet and text condition again).
        // Dec 8: and where cells move (a sandbox's own new elements numbered again when it adds
        // more: every rule reading text worked out again, 12 to 13 s a call), with its text
        // cells moved to the new numbers, as `rebuild` moves them for the feed that follows.
        let moved_own = if mv.is_same() || rebuild_only() { None } else { old.and_then(|o| self.text.moved(o, |c, k| mv.coord(c, k), |c| mv.cube_of(c))) };
        let held = if mv.is_same() || (moved_own.is_none() && !rebuild_only()) { old.and_then(|o| self.text.overlay(o)) } else { None };
        let own = held.as_deref();
        let prep = |e: &mut crate::engine::Engine<K>| match &moved_own {
            Some(t) => {
                let mut t = t.clone();
                self.copy_reshaped_texts(&e.model, &mut t);
                self.prep_texts(e, Some(&t))
            }
            None => self.prep_texts(e, own),
        };
        let prep: Option<&dyn Fn(&mut crate::engine::Engine<K>)> = if mv.is_same() || !rebuild_only() { Some(&prep) } else { None };
        let mut derived = engine.derive(old, runtime, &remap, &same_rule, &dirty, &keeps_ids, same_values, prep).map_err(|e| self.load_err(e))?;
        if let (Ok(e), Some(full), Some(xs)) = (&mut derived, full, xs.as_deref()) {
            let t = std::time::Instant::now();
            // No cell at a new element unless a rule worked out again put one there.
            let none_at = (0..e.model.cubes.len()).filter(|&ci| dirty[ci].iter().any(|&x| x)).all(|ci| {
                let dims = &e.model.cubes[ci].dims;
                (0..dims.len()).filter(|&p| xs[dims[p]].iter().any(|&x| x)).all(|p| {
                    let keep: Vec<Vec<bool>> = dims.iter().enumerate()
                        .map(|(q, &d)| if q == p { xs[d].clone() } else { vec![true; e.model.dims[d].n()] }).collect();
                    e.cells_where(None, ci, &keep).map_or(false, |c| c.is_empty())
                })
            });
            let gives = new_only.iter().enumerate()
                .find_map(|(ci, rs)| rs.iter().enumerate().find(|&(ri, &o)| o && e.gives_new_cells(ci, ri, xs, none_at)).map(|(ri, _)| (ci, ri)));
            phase("new elements checked", t);
            if let Some((ci, ri)) = gives {
                if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                    eprintln!("derive: rule {} gives new elements cells: every rule again", e.model.cubes[ci].rules[ri].name);
                }
                // The model back from the engine set aside (building it changes no part of it).
                let none = crate::model::Model::from_text(r#"{"model":"","dims":[],"cubes":[]}"#).map_err(|e| self.load_err(e))?;
                let spare = std::mem::replace(&mut e.model, none);
                if stet_rebuild(&full, &spare) {
                    return Ok(Err((spare, meta, doc)));
                }
                dirty = full;
                derived = engine.derive(old, spare, &remap, &same_rule, &dirty, &keeps_ids, same_values, prep).map_err(|e| self.load_err(e))?;
            } else if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                eprintln!("derive: new elements get no rule cells ({} rules kept, none_at {none_at})", new_only.iter().flatten().filter(|&&x| x).count());
            }
        }
        let engine = match derived {
            Ok(engine) => engine,
            Err((clashes, runtime)) => {
                // Inputs a rule that stets now covers go to its companion: the rebuild routes them.
                if clashes.iter().any(|(ci, _, ri)| runtime.cubes[*ci].rules[*ri].stet_ref.is_some()) {
                    if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                        eprintln!("derive: inputs under a rule that stets: rebuild");
                    }
                    return Ok(Err((runtime, meta, doc)));
                }
                let n = clashes.len();
                let shown = clashes.iter().take(10).map(|(ci, c, ri)| {
                    let cell: Vec<String> = c.iter().enumerate()
                        .map(|(p, &e)| meta.dimensions[meta.cubes[*ci].dims[p]].elements[e as usize].name.clone()).collect();
                    format!("{}: {} (rule '{}')", meta.cubes[*ci].name, cell.join(", "), names[*ci][*ri])
                }).collect();
                return Err(structure_err(format!("The rules would calculate {n} cell{} that hold inputs.", if n == 1 { "" } else { "s" }), shown,
                                         "Clear those cells in this sandbox first (write_cells with an empty value), or give the rule a target that leaves them alone."));
            }
        };
        phase("derived engine", t);
        // Dec 8: which cubes' rules were worked out again since the base: this derive's dirty
        // rules, and what the engine it came from had (none for the base's own engine).
        let mut engine = engine;
        let side = old.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o)).and_then(|s| s.side);
        let before: Option<Vec<bool>> = match side {
            None => Some(vec![false; self.eng(old).model.cubes.len()]),
            Some(id) => self.sides[&id].engine.rules_changed.clone(),
        };
        engine.rules_changed = before.map(|was| {
            // Dec 11: the rules worked out again only. A rule changed only at new elements that the
            // derive kept (it checked they give the new elements no cell) holds the base's cells,
            // so rule_warnings has nothing new to find in it (it scanned the whole cube, 87M cells
            // at full size: 8.6 s of every validate and commit after an add). When one does give
            // cells, `dirty` is the full set and holds it. NIISA_CHECK_RULE_SCAN=1 compares with
            // a scan of every cube.
            let mut now: Vec<bool> = dirty.iter().map(|c| c.iter().any(|&x| x)).collect();
            for (ci, _) in was.iter().enumerate().filter(|(_, &x)| x) {
                if let Some(to) = mv.cube_of(ci) {
                    now[to] = true;
                }
            }
            now
        });
        // Dec 11: which cubes hold the base's cells exactly: copied clean by this derive (the same
        // cube, keys and store, no write in it), no rule of it worked out again, and so in the
        // engine it came from (the base's own: every cube).
        let was_base: Option<Vec<bool>> = match side {
            None => Some(vec![true; self.eng(old).model.cubes.len()]),
            Some(id) => self.sides[&id].engine.cells_as_base.clone(),
        };
        engine.cells_as_base = was_base.map(|was| {
            (0..engine.model.cubes.len()).map(|to| {
                engine.copied_clean.get(to).copied().unwrap_or(false) && !dirty.get(to).is_some_and(|d| d.iter().any(|&x| x))
                    && mv.cube_of(to) == Some(to) && was.get(to).copied().unwrap_or(false)
            }).collect()
        });
        // Testing only: every view, reused or filled, must hold what a fresh fill would.
        if std::env::var("NIISA_CHECK_VIEWS").is_ok_and(|v| v == "1") {
            engine.check_views().map_err(|e| self.load_err(format!("derived engine: {e}")))?;
        }
        Ok(Ok(crate::api::Side { engine, meta, doc: Some(doc), export: None }))
    }

    /// A sandbox's patterns after its model changed (api.py _move_spreads): `base`'s, and its own
    /// spreads moved by name.
    pub(crate) fn move_spreads(&mut self, si: usize, mv: &Move, base: std::sync::Arc<std::collections::HashMap<crate::api::CellKey, crate::api::Pattern>>) {
        let sb = self.sandboxes[si].work_mut();
        let own: Vec<(crate::api::CellKey, crate::api::Pattern)> =
            sb.spread_here.iter().filter_map(|k| sb.patterns.get(k).map(|p| (k.clone(), p.clone()))).collect();
        let mut patterns = base;
        sb.spread_here.clear();
        for (k, p) in own {
            if let (Some(to), Some(moved)) = (mv.key(&k), mv.pattern(k.0, &p)) {
                std::sync::Arc::make_mut(&mut patterns).insert(to.clone(), moved);
                sb.spread_here.insert(to);
            }
        }
        sb.patterns = patterns;
    }

    /// Install a sandbox's replayed operations in place (api.py _restructure): its overlay moves to
    /// the new Side, keeping its id, its text moved by name. Nothing changes if it fails. Returns
    /// the writes dropped (their element or cube is gone).
    ///
    /// 5b.1 (docs/sandbox-rebuilds.md): in a structure call's plan pass (`planning`) it records
    /// the rebuild and stops the call there, changing nothing; the rebuild is then made beside
    /// readers (`build_planned`), and the call run again installs it.
    pub(crate) fn restructure_ops(&mut self, si: usize, ops: Vec<Value>, force: bool) -> Res<Vec<crate::api::CellKey>> {
        self.leave(); // structure tools read the sandbox's names; the rebuild works on the base's meta
        let sandbox = self.sandboxes[si].id.clone();
        if self.planning {
            *self.rebuild_slot.lock().unwrap_or_else(|p| p.into_inner()) = Some(RebuildSlot::Pending { sandbox, ops, force });
            return Err(deferred());
        }
        let ready = {
            let mut slot = self.rebuild_slot.lock().unwrap_or_else(|p| p.into_inner());
            match slot.take() {
                Some(RebuildSlot::Ready { sandbox: s, ops: o, force: f, rebuilt }) if s == sandbox && o == ops && f == force => Some(rebuilt),
                _ => None,
            }
        };
        let rebuilt = match ready {
            Some(r) => r?,
            None => self.rebuild(si, &ops, force)?,
        };
        self.install(si, rebuilt)
    }

    /// 5b.1, beside readers (`&self`): make the rebuild a plan pass recorded, for the call's
    /// publish to install. A panic is left for the publish, which rebuilds and reports it.
    pub fn build_planned(&self) {
        let pending = {
            let mut slot = self.rebuild_slot.lock().unwrap_or_else(|p| p.into_inner());
            match slot.take() {
                Some(RebuildSlot::Pending { sandbox, ops, force }) => (sandbox, ops, force),
                other => {
                    *slot = other;
                    return;
                }
            }
        };
        let (sandbox, ops, force) = pending;
        let Some(si) = self.sandboxes.iter().position(|s| s.id == sandbox) else { return };
        if let Ok(rebuilt) = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| self.rebuild(si, &ops, force))) {
            *self.rebuild_slot.lock().unwrap_or_else(|p| p.into_inner()) = Some(RebuildSlot::Ready { sandbox, ops, force, rebuilt });
        }
    }

    /// What a plan pass must leave as it was (NIISA_CHECK_PLAN): the version, every sandbox's
    /// operations, writes, side, answers kept for op_id and text cells, and the model document.
    pub fn plan_fingerprint(&self) -> String {
        let mut out = format!("v{} sides{} next{} doc{}", self.version, self.sides.len(), self.next_side,
                              self.source.as_ref().map(|d| d.to_string().len()).unwrap_or(0));
        for sb in &self.sandboxes {
            let texts = self.text.overlay(sb.overlay).map(|o| o.iter().map(|m| m.len()).sum::<usize>()).unwrap_or(0);
            let (writes, kept) = { let w = sb.work(); (w.writes.len(), w.ops.len()) };
            out += &format!("|{} {} ops{} writes{} side{:?} kept{} texts{} subsets{}", sb.id, serde_json::to_string(&sb.structure).unwrap_or_default(),
                            sb.structure.len(), writes, sb.side, kept, texts, sb.subsets.len());
        }
        out
    }

    /// The base's text cells of each cube `model` gives another shape (restructure_cube add),
    /// copied into a sandbox's own text cells at their place in `model`, unless it holds them
    /// already (text.rs HIDE; Dec 6: the sandbox looked them up at its own shape and saw none).
    pub(crate) fn copy_reshaped_texts(&self, model: &crate::model::Model, own: &mut crate::text::Own) {
        let to = Move::new(&self.engine.model, model);
        for c in (0..self.engine.model.cubes.len()).filter(|&c| to.reshaped(c)) {
            if let Some(c2) = to.cube_of(c).filter(|&c2| !crate::text::hidden(own, c2)) {
                self.text.copy_base(own, c, c2, |k| to.coord(c, k).map(|x| x.1));
            }
        }
    }

    /// The expensive part of `restructure_ops`, changing nothing (it takes `&self`): the
    /// sandbox's new engine built from the base and its operations, and given the text cells its
    /// rules read, at the new numbers (the sandbox's own are moved there only by `install`).
    pub(crate) fn rebuild(&self, si: usize, ops: &[Value], force: bool) -> Res<Rebuilt<K>> {
        if std::env::var("NIISA_TEST_SLOW_PREPARE").is_ok_and(|t| t == "rebuild") {
            std::thread::sleep(std::time::Duration::from_millis(1500)); // tests: a rebuild that takes a known time
        }
        let overlay = self.sandboxes[si].overlay;
        let (writes, back) = { let w = self.sandboxes[si].work(); (w.writes.clone(), w.brought.as_ref().map(|b| b.0.clone())) };
        let mut built = self.replay_ops_with(ops, &writes, Some(overlay), true, None, force, back.as_ref())?;
        let mut texts = None;
        let mv = &built.mv;
        if let Some(side) = built.side.as_mut() {
            let before = match self.sandboxes[si].side {
                Some(id) => &self.sides[&id].meta,
                None => &self.meta,
            };
            check_new_names(before, &side.meta)?;
            // The sandbox's text cells at the new model's cube and element numbers: the new
            // engine's rules read them by those (Nov 30: an add_cube that moved a cube a
            // sandbox's rules read text from fed them another cube's cells, and panicked).
            if !mv.is_same() {
                texts = self.text.moved(overlay, |c, k| mv.coord(c, k), |c| mv.cube_of(c));
            }
            if let Some(t) = texts.as_mut() {
                self.copy_reshaped_texts(&side.engine.model, t);
            }
            let held;
            let own = match &texts {
                Some(t) => Some(t),
                None => {
                    held = self.text.overlay(overlay);
                    held.as_deref()
                }
            };
            let t = std::time::Instant::now();
            self.feed_texts_with(&mut side.engine, own).map_err(internal_err)?;
            phase("feed texts", t);
        }
        Ok(Rebuilt { built, texts, writes })
    }

    /// The rest of `restructure_ops`: the rebuilt engine and everything the sandbox keeps moved
    /// to it (quick; with the server alone).
    fn install(&mut self, si: usize, rebuilt: Rebuilt<K>) -> Res<Vec<crate::api::CellKey>> {
        let Rebuilt { mut built, texts, writes } = rebuilt;
        let overlay = self.sandboxes[si].overlay;
        let was_cleared: Vec<crate::api::CellKey> = writes.iter().filter(|(_, w)| w.op_id == json!(crate::api::DELETED)).map(|(k, _)| k.clone()).collect();
        if let Some(mut side) = built.side.take() {
            if let Some(t) = texts {
                self.text.restore_overlay(overlay, t); // at the new numbers, as fed to the new engine
            }
            self.eng_mut(Some(overlay)).drop_overlay(overlay);
            side.engine.create_overlay_at(overlay);
            let id = self.next_side;
            self.next_side += 1;
            self.sides.insert(id, side);
            self.sandboxes[si].side = Some(id);
            self.drop_unused_sides();
        }
        if !built.mv.is_same() {
            let sb = self.sandboxes[si].work();
            let base: std::collections::HashMap<_, _> =
                sb.patterns.iter().filter(|(k, _)| !sb.spread_here.contains(*k)).map(|(k, v)| (k.clone(), v.clone())).collect();
            drop(sb);
            self.move_spreads(si, &built.mv, std::sync::Arc::new(base));
        }
        // 8b: a delete's text clears live in the sandbox's text overlay too.
        for k in was_cleared.iter().filter_map(|k| built.mv.key(k)) {
            self.text.unset_in(overlay, k.0, &k.1);
        }
        let now: Vec<crate::api::CellKey> = built.writes.iter().filter(|(_, w)| w.op_id == json!(crate::api::DELETED)).map(|(k, _)| k.clone()).collect();
        for k in now {
            if self.eng(Some(overlay)).model.cell_type(k.0, &k.1).text {
                self.text.set_in(overlay, k.0, &k.1, None);
            }
        }
        // 8b.2: a type change's conversions live in the sandbox's text overlay too: text where a
        // cell became text, none where text became a number (earlier ones undone first).
        let derived = |w: &crate::api::Write| w.op_id == json!(crate::api::RETYPED) || w.op_id == json!(crate::api::GROWN);
        for k in writes.iter().filter(|(_, w)| derived(w)).filter_map(|(k, _)| built.mv.key(k)) {
            self.text.unset_in(overlay, k.0, &k.1);
        }
        let retyped: Vec<(crate::api::CellKey, Option<u32>)> = built.writes.iter().filter(|(_, w)| derived(w))
            .map(|(k, w)| (k.clone(), match &w.value { Some(crate::api::In::Text(t)) => Some(*t), _ => None })).collect();
        for (k, t) in retyped {
            if t.is_some() || self.eng(Some(overlay)).model.cell_type(k.0, &k.1).text || self.text.get(None, k.0, &k.1).is_some() {
                self.text.set_in(overlay, k.0, &k.1, t);
            }
        }
        let sb = &mut self.sandboxes[si];
        sb.subsets = std::mem::take(&mut built.subsets);
        sb.structure = std::mem::take(&mut built.structure);
        let work = sb.work_mut();
        work.writes = std::mem::take(&mut built.writes);
        work.validated = None;
        work.summed = built.summed; // Dec 8: what removes with keep sum made, as built now
        Ok(built.dropped)
    }

    /// Add one operation to a sandbox through the rebuild path; sets its "was".
    /// A description set in a sandbox without a rebuild (docs/texts-before-rules.md, fix 2): kept
    /// in its operations (a later rebuild replays it), its "was" from the sandbox's document, and
    /// applied to its Side's meta and document, or to its own labels when it has no Side.
    fn set_label(&mut self, si: usize, op: &mut Value) {
        self.leave(); // the sandbox's meta goes back to where it is kept, then is changed there
        let clean = without_was(op);
        // Its "was" against the base's document with the sandbox's earlier operations, as a
        // rebuild works it out (replay_ops); a Side's document is the compiled export. A rename
        // replaces nothing (apply_to_document).
        op["was"] = if is_name_label(&clean) {
            Value::Null
        } else {
            let ops: Vec<Value> = self.sandboxes[si].structure.iter().map(without_was).collect();
            let mut doc = self.source.as_ref().map(|d| document_with(d, &ops)).unwrap_or(Value::Null);
            if doc.is_null() { Value::Null } else { apply_all(&mut doc, std::slice::from_ref(&clean)).pop().unwrap_or(Value::Null) }
        };
        self.sandboxes[si].structure.push(op.clone());
        self.sandboxes[si].work_mut().validated = None;
        // A sandbox's own engine keeps them in its meta and document; otherwise `enter` applies
        // them for each call (a base's old engine kept for sandboxes is shared by them).
        if let Some(id) = self.sandboxes[si].side.filter(|id| self.sides[id].doc.is_some()) {
            let side = self.sides.get_mut(&id).unwrap();
            side.export = None; // its document changes
            if let Some(d) = side.doc.as_mut() {
                apply_all(d, std::slice::from_ref(&clean));
            }
            apply_label(&mut side.meta, &clean);
            if is_reorder_op(&clean) {
                apply_reorder_model(&mut side.engine.model, &side.meta, &clean);
            }
            if is_name_label(&clean) {
                rename_in_engine(&mut side.engine, &clean); // its ledger names the element by the document's name
            }
        }
        // The rest of the call sees the sandbox as it is now, the new label too (a rename's new
        // name); the server leaves after the call.
        let sid = self.sandboxes[si].id.clone();
        self.enter(&sid);
    }

    /// Dec 9: whether a move only reorders a parent's children and can be a label (no rebuild):
    /// where the sandbox sees the base's model as it is now (as for descriptions), no rule reads
    /// the last leaf under a total, and not with NIISA_REBUILD=1 (the rebuild, for comparison).
    fn reorders_as_label(&self, si: usize, op: &Value) -> bool {
        if !is_reorder_op(op) || rebuild_only() || self.engine.model.reads_last_leaf() {
            return false;
        }
        match self.sandboxes[si].side {
            None => true,
            Some(id) => self.sides[&id].doc.is_some() && self.structure_since(self.sandboxes[si].base_version).is_empty()
                && !self.sides[&id].engine.model.reads_last_leaf(),
        }
    }

    /// Dec 10 (the user: structure changes that touch nothing else should cost nothing): whether
    /// an element rename can be a label (no rebuild). A rename keeps the element's id, so cells,
    /// totals and rules keep their values, unless a name is read as a value: a rule that looks an
    /// element of the dimension up by a text (its cells may name the old or the new name), a rule
    /// or subset whose text names it (rewritten, so compiled again), or a link cube on the
    /// dimension (filled by name). Only where the sandbox sees the base's model as it is now (as
    /// for descriptions), no deleted element holds the new name, and not with NIISA_REBUILD=1.
    fn renames_as_label(&self, si: usize, op: &Value) -> bool {
        if op["op"] != "rename" || op["kind"] != "element" || rebuild_only() {
            return false;
        }
        let why = self.rename_rebuilds(si, op);
        if let Some(why) = why {
            if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                eprintln!("rename: not a label: {why}");
            }
            return false;
        }
        if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
            eprintln!("rename: a label (no engine made)");
        }
        true
    }

    /// Why an element rename takes the rebuild (`renames_as_label`), or None.
    fn rename_rebuilds(&self, si: usize, op: &Value) -> Option<&'static str> {
        if !self.retirements(si, op).is_empty() {
            return Some("a deleted element gives up the name");
        }
        let engine = match self.sandboxes[si].side {
            None => &self.engine,
            Some(id) => {
                if self.sides[&id].doc.is_none() || !self.structure_since(self.sandboxes[si].base_version).is_empty() {
                    return Some("the sandbox is behind the base");
                }
                &self.sides[&id].engine
            }
        };
        let meta = self.sandbox_meta(si);
        let Some(d) = meta.dimensions.iter().position(|x| !x.deleted && normalise(&x.name) == normalise(op["dimension"].as_str().unwrap_or_default())) else { return Some("no such dimension") };
        if meta.cubes.iter().any(|c| c.rules.iter().any(|r| crate::renames::may_name(r, op))) {
            return Some("a rule's text can name it");
        }
        // as the document's rename rewrites subsets (renames::rename_document)
        if meta.dimensions.iter().any(|x| x.subsets.iter().any(|s| !s.standard && crate::renames::subset(&s.spec, &x.name, op) != s.spec)) {
            return Some("a subset names it");
        }
        if meta.cubes.iter().any(|c| c.kind == "link" && c.dims.contains(&d)) {
            return Some("a link cube has the dimension");
        }
        let Some(gd) = engine.model.dims.iter().position(|x| normalise(&x.name) == normalise(&meta.dimensions[d].name)) else { return Some("no such dimension in the engine") };
        engine.model.looks_up(gd).then_some("a rule looks elements of the dimension up by name")
    }

    pub(crate) fn restructure(&mut self, si: usize, op: &mut Value) -> Res<()> {
        if op.get("retired").is_none() {
            for mut retire in self.retirements(si, op) {
                self.restructure(si, &mut retire)?;
            }
        }
        let mut ops: Vec<Value> = self.sandboxes[si].structure.iter().map(without_was).collect();
        ops.push(without_was(op));
        self.restructure_ops(si, ops, false)?;
        op["was"] = self.sandboxes[si].structure.last().unwrap()["was"].clone();
        Ok(())
    }

    /// api.py _retirements: renames that move deleted objects out of the names `op` brings in
    /// (Dec 5, docs/cube-restructure.md B2). A deleted cube, dimension, attribute or element keeps
    /// its id, cells and history but gives up its name, taking a free one like 'Orders (deleted)'.
    fn retirements(&self, si: usize, op: &Value) -> Vec<Value> {
        let meta: &crate::meta::Meta = match self.sandboxes[si].side { Some(sd) => &self.sides[&sd].meta, None => &self.meta };
        let mut out = Vec::new();
        for (kind, dname, name) in new_names(op) {
            let key = normalise(&name);
            // Dec 11: the deleted object holding the name first, and the names held only when one
            // does (they were copied for every new name: a load adding 500 parents to a 100K
            // dimension copied 100K names 1,000 times, 1.5 s of a 100K move).
            let dm = match kind {
                "cube" | "dimension" => None,
                _ => match meta.dimensions.iter().find(|d| normalise(&d.name) == normalise(&dname)) {
                    Some(dm) => Some(dm),
                    None => continue,
                },
            };
            let hit: Option<String> = match (kind, dm) {
                ("cube", _) => meta.cubes.iter().find(|c| c.deleted && normalise(&c.name) == key).map(|c| c.name.clone()),
                ("dimension", _) => meta.dimensions.iter().find(|d| d.deleted && normalise(&d.name) == key).map(|d| d.name.clone()),
                ("attribute", Some(dm)) => dm.attributes.iter().find(|a| normalise(&a.0) == key && dm.attr_gone(&a.0)).map(|a| a.0.clone()),
                (_, Some(dm)) => dm.elements.iter().find(|e| e.deleted && normalise(&e.name) == key).map(|e| e.name.clone()),
                _ => None,
            };
            let Some(hit) = hit else { continue };
            let held: Vec<String> = match (kind, dm) {
                ("cube", _) => meta.cubes.iter().filter(|c| c.kind != "attribute").map(|c| c.name.clone()).collect(),
                ("dimension", _) => meta.dimensions.iter().map(|d| d.name.clone()).collect(),
                ("attribute", Some(dm)) => dm.attributes.iter().map(|a| a.0.clone()).collect(),
                (_, Some(dm)) => dm.elements.iter().map(|e| e.name.clone()).collect(),
                _ => Vec::new(),
            };
            let taken: std::collections::HashSet<String> = held.iter().map(|n| normalise(n)).collect();
            let mut n = 1;
            let retired = loop {
                let tail = if n == 1 { " (deleted)".to_string() } else { format!(" (deleted {n})") };
                let cut: String = hit.chars().take(NAME_LIMIT - tail.chars().count()).collect();
                let r = format!("{cut}{tail}");
                if !taken.contains(&normalise(&r)) {
                    break r;
                }
                n += 1;
            };
            let mut r = json!({"op": "rename", "kind": kind});
            if kind == "element" || kind == "attribute" {
                r["dimension"] = json!(dname);
            }
            r["from"] = json!(hit);
            r["to"] = json!(retired);
            r["retired"] = json!(true);
            out.push(r);
        }
        out
    }

    fn structure_sandbox(&self, args: &Map<String, Value>) -> Res<(usize, Option<String>, Option<Value>)> {
        let sandbox = args.get("sandbox").filter(|s| truthy(Some(s))).map(as_str);
        let Some(sid) = sandbox else {
            return Err(structure_err("Structure changes go in a sandbox.", vec!["sandbox".into()],
                                     "Call create_sandbox, pass its id as sandbox, review with diff_sandbox, then commit_sandbox."));
        };
        self.sandbox(&sid)?;
        let si = self.sandboxes.iter().position(|s| s.id == sid).unwrap();
        let op_id = args.get("op_id").filter(|o| truthy(Some(o))).map(|o| o.to_string());
        let replayed = op_id.as_ref().and_then(|k| self.sandboxes[si].work().ops.get(k).cloned()).map(|prev| {
            let mut r = prev;
            r["replayed"] = json!(true);
            r
        });
        Ok((si, op_id, replayed))
    }

    /// api.py _check_peer_cycles: before a commit that changes structure, with the server's other
    /// models given (peers), refused when rules of different models would read each other through
    /// links in a circle. load_dimension and batch commit through here too.
    pub(crate) fn check_peer_cycles(&self, si: usize) -> Res<()> {
        let Some(peers) = &self.peers else { return Ok(()) };
        if self.sandboxes[si].structure.is_empty() || self.source.is_none() {
            return Ok(());
        }
        let Ok(mine) = self.sandbox_document(si) else { return Ok(()) };
        let mut parsed = Vec::new();
        for (name, doc) in peers {
            match crate::compile::parse_graph(doc.as_ref().unwrap_or(&mine)) {
                Ok(mut p) => {
                    p.name = name.clone();
                    parsed.push(p);
                }
                Err(_) if doc.is_none() => return Ok(()), // the commit itself explains
                Err(_) => {}
            }
        }
        let refs: Vec<&crate::compile::Parsed> = parsed.iter().collect();
        crate::compile::check_models_cycles(&refs).map_err(from_compile)
    }

    pub(crate) fn sandbox_document(&self, si: usize) -> Res<Value> {
        let Some(source) = &self.source else { return Err(Self::no_document()) };
        Ok(document_with(source, &self.sandboxes[si].structure))
    }

    // ----- save_rule --------------------------------------------------------------------------
    pub fn save_rule(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        let c = self.cube(args.get("cube").unwrap_or(&Value::Null))?;
        let cname = self.meta.cubes[c].name.clone();
        if self.meta.cubes[c].of.is_some() {
            let model_cubes: Vec<String> = self.meta.cubes.iter().filter(|x| x.of.is_none() && !x.deleted).map(|x| x.name.clone()).collect();
            return Err(api_err(format!("Cube '{cname}' holds attribute values and has no rules."), model_cubes, "Save rules on one of the model's cubes."));
        }
        let doc = self.sandbox_document(si)?;
        let rules: Vec<Value> = doc["cubes"].as_array().into_iter().flatten()
            .find(|x| normalise(x["name"].as_str().unwrap_or_default()) == normalise(&cname))
            .and_then(|x| x["rules"].as_array().cloned()).unwrap_or_default();
        let names: Vec<String> = rules.iter().map(|r| rule_name(r).unwrap_or_default()).collect();
        let rule = args.get("rule").filter(|r| !r.is_null());
        let delete = truthy(args.get("delete"));
        let name = args.get("name").filter(|n| !n.is_null());
        let before = args.get("before").filter(|b| !b.is_null());
        if delete && rule.is_some() {
            return Err(api_err("Give a rule, or delete: true with the rule's name, not both.", vec!["rule".into(), "delete".into()],
                               "Pass rule to add or replace a rule, or name and delete: true to delete one."));
        }
        let mut op = if delete {
            let shown = name.map_or("None".to_string(), crate::compile::py_str_pub);
            let at = name.and_then(|_| names.iter().find(|n| normalise(n) == normalise(&shown)));
            let Some(at) = at else {
                return Err(api_err(format!("Cube '{cname}' has no rule '{shown}'."), if names.is_empty() { vec!["(no rules)".into()] } else { names },
                                   "Name one of the cube's rules; describe_model lists them."));
            };
            json!({"op": "delete_rule", "cube": cname, "rule": at})
        } else {
            let Some(rule) = rule else {
                return Err(api_err("Give the rule, or delete: true with the rule's name to delete one.", vec!["rule".into(), "delete".into()],
                                   r#"Write rule like "rule margin for all: [Margin] = [Revenue] - [Costs]"."#));
            };
            let definition = match rule {
                Value::String(_) => rule.clone(),
                Value::Object(m) if m.get("rule").is_some_and(|r| r.is_string()) => rule.clone(),
                other => return Err(api_err(format!("A rule is a string or an object with a 'rule' string, not {}.", crate::write::py_repr(other)),
                                            vec!["rule".into()],
                                            r#"Write rule like "rule margin for all: [Margin] = [Revenue] - [Costs]", or {"rule": "...", "description": "..."}."#)),
            };
            let given = rule_name(&definition);
            if let Some(n) = name {
                let shown = crate::compile::py_str_pub(n);
                if given.as_ref().is_none_or(|g| normalise(&shown) != normalise(g)) {
                    let problem = match &given {
                        Some(g) => format!("The rule is named '{g}' in its text, not '{shown}'."),
                        None => format!("The rule's text does not start with rule {shown} for ..."),
                    };
                    return Err(api_err(problem, vec![given.clone().unwrap_or_else(|| "rule".into())],
                                       "Leave name out when saving a rule; a rule is named in its text: rule <name> for leaves|totals|all: ..."));
                }
            }
            let current = given.as_ref().and_then(|g| names.iter().find(|n| normalise(n) == normalise(g)).cloned());
            let mut before_name = Value::Null;
            if let Some(b) = before {
                let shown = crate::compile::py_str_pub(b);
                let target = names.iter().find(|n| normalise(n) == normalise(&shown));
                let own = |n: &String| given.as_ref().is_some_and(|g| normalise(n) == normalise(g));
                match target {
                    Some(t) if !own(t) => before_name = json!(t),
                    _ => {
                        let others: Vec<String> = names.iter().filter(|n| !own(n)).cloned().collect();
                        return Err(api_err(format!("Cube '{cname}' has no other rule '{shown}' to put this rule before."),
                                           if others.is_empty() { vec!["(no other rules)".into()] } else { others },
                                           "Name another of the cube's rules, or leave before out: a replaced rule keeps its place and a new one goes last."));
                    }
                }
            }
            json!({"op": "save_rule", "cube": cname, "rule": current.or(given).unwrap_or_default(), "definition": definition, "before": before_name})
        };
        self.restructure(si, &mut op)?;
        let verb = if delete { "Deleted" } else { "Saved" };
        let result = json!({"context": self.context(Some(c), Some(&sid))?, "changes": [op],
                            "note": format!("{verb} in sandbox {sid}: read_slice, explain_cell and writes in this sandbox use it; commit_sandbox makes it part of the model.")});
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    // ----- set_metadata -----------------------------------------------------------------------
    pub fn set_metadata(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        let arg = |k: &str| args.get(k).filter(|v| !v.is_null());
        if arg("element").is_some() && arg("dimension").is_none() {
            return Err(api_err("An element is named with its dimension.", vec!["dimension".into()],
                               r#"Pass dimension as well, for example {"dimension": "Account", "element": "Revenue"}."#));
        }
        if arg("cube").is_some() && arg("dimension").is_some() {
            return Err(api_err("Give a dimension (and element) or a cube, not both.", vec!["dimension".into(), "cube".into()],
                               "Set one thing's labels per call."));
        }
        if arg("attribute").is_some() && arg("dimension").is_none() {
            return Err(api_err("An attribute is named with its dimension.", vec!["dimension".into()],
                               r#"Pass dimension as well, for example {"dimension": "Entity", "attribute": "Region"}."#));
        }
        if arg("attribute").is_some() && arg("element").is_some() {
            return Err(api_err("Give an element or an attribute, not both.", vec!["element".into(), "attribute".into()],
                               "Set one thing's labels per call."));
        }
        let mut target = Map::new();
        if let Some(d) = arg("dimension") {
            let di = self.dimension_index(d)?;
            target.insert("dimension".into(), json!(self.meta.dimensions[di].name));
            if let Some(e) = arg("element") {
                let dims = self.side_dims(si);
                let dim = &dims[di];
                let id = Self::resolve(dim, &crate::compile::py_str_pub(e))?;
                target.insert("element".into(), json!(dim.elements[id as usize].name));
            }
            if let Some(a) = arg("attribute") {
                let d = &self.meta.dimensions[di];
                let live: Vec<String> = d.attributes.iter().filter(|x| !d.attr_gone(&x.0)).map(|x| x.0.clone()).collect();
                let given = crate::compile::py_str_pub(a);
                let Some(hit) = live.iter().find(|n| normalise(n) == normalise(&given)).cloned() else {
                    let dname = &self.meta.dimensions[di].name;
                    return Err(api_err(format!("Dimension '{dname}' has no attribute '{given}'."), if live.is_empty() { vec!["(no attributes)".into()] } else { live },
                                       "Name one of its attributes, or declare one with add_attribute."));
                };
                target.insert("attribute".into(), json!(hit));
            }
        } else if let Some(c) = arg("cube") {
            let ci = self.cube(c)?;
            target.insert("cube".into(), json!(self.meta.cubes[ci].name));
        }
        // Attribute dimensions and cubes ('#_Month_', '#_Month') are made by the compiler and are
        // not in the model document, so they have no labels of their own (Dec 2: this panicked and
        // the reopen lost the model's open sandboxes).
        for (key, list) in [("dimension", "dimensions"), ("cube", "cubes")] {
            let Some(name) = target.get(key).and_then(|v| v.as_str()) else { continue };
            // the sandbox's own document where it has one: a dimension or cube it added is there
            let doc = self.sandboxes[si].side.and_then(|sd| self.sides.get(&sd)).and_then(|sd| sd.doc.as_ref()).or(self.source.as_ref());
            let in_doc = doc.is_none_or(|d| d[list].as_array().is_some_and(|a| a.iter().any(|x| normalise(x["name"].as_str().unwrap_or_default()) == normalise(name))));
            if !in_doc {
                return Err(api_err(format!("'{name}' holds attribute values and is made from its dimension; it has no description or settings of its own."),
                                   vec![], "Set the labels of the dimension the attribute belongs to instead."));
            }
        }
        let target = Value::Object(target);
        let kind = target_kind(&target);
        let valid: Vec<String> = match kind {
            "model" => vec!["description", "settings"],
            "element" => vec!["description", "unit", "aliases", "type", "format"],
            "dimension" => vec!["description", "default", "display_alias", "closed_through"],
            "attribute" => vec!["description"],
            _ => vec!["description", "default_type", "default_format", "type_dimensions"],
        }.into_iter().map(String::from).collect();
        let given: Vec<(&str, &Value)> = ["description", "unit", "aliases", "settings", "default", "display_alias", "closed_through", "type", "format",
                                          "default_type", "default_format", "type_dimensions"]
            .into_iter().filter_map(|k| arg(k).map(|v| (k, v))).collect();
        let round = arg("round");
        if let Some(r) = round.filter(|r| !r.is_boolean()) {
            return Err(api_err(format!("round must be true or false, not {}.", crate::write::py_repr(r)), vec!["round".into()],
                               "Pass round: true to round values to a narrower type."));
        }
        let round = round.and_then(|r| r.as_bool()).unwrap_or(false);
        if round && !given.iter().any(|(k, _)| matches!(*k, "type" | "default_type" | "type_dimensions")) {
            return Err(api_err("round goes with a type change.", vec!["type".into(), "default_type".into(), "type_dimensions".into()],
                               "Pass round with type (an element), or default_type or type_dimensions (a cube)."));
        }
        let clear = arg("clear");
        if let Some(c) = clear.filter(|c| !c.is_boolean()) {
            return Err(api_err(format!("clear must be true or false, not {}.", crate::write::py_repr(c)), vec!["clear".into()],
                               "Pass clear: true to clear text that is not a number."));
        }
        let clear = clear.and_then(|c| c.as_bool()).unwrap_or(false);
        if clear && !given.iter().any(|(k, _)| matches!(*k, "type" | "type_dimensions")) {
            return Err(api_err("clear goes with a type change.", vec!["type".into(), "type_dimensions".into()],
                               "Pass clear with type (an element) or type_dimensions (a cube), when text becomes a number."));
        }
        if given.is_empty() {
            return Err(api_err(format!("Give something to set on the {kind}."), valid.clone(), format!("On the {kind}, set {}.", valid.join(", "))));
        }
        for (k, _) in &given {
            if !valid.iter().any(|v| v == k) {
                return Err(api_err(format!("{k} cannot be set on the {kind}."), valid.clone(), format!("On the {kind}, set {}.", valid.join(", "))));
            }
        }
        for (k, v) in &given {
            if matches!(*k, "description" | "unit" | "default" | "display_alias" | "closed_through" | "type" | "format" | "default_type" | "default_format")
                && !v.is_string()
            {
                return Err(api_err(format!("{k} must be text, not {}.", crate::write::py_repr(v)), vec![k.to_string()],
                                   format!(r#"Write {k} as a string; "" clears it."#)));
            }
        }
        let doc = self.sandbox_document(si)?;
        let named_in = |list: &Value, name: &Value| -> Value {
            list.as_array().into_iter().flatten().find(|x| normalise(x["name"].as_str().unwrap_or_default()) == normalise(name.as_str().unwrap_or_default()))
                .cloned().unwrap_or(Value::Null)
        };
        let holder = match kind {
            "model" => doc.clone(),
            "cube" => named_in(&doc["cubes"], &target["cube"]),
            "dimension" => named_in(&doc["dimensions"], &target["dimension"]),
            _ => {
                let dim = named_in(&doc["dimensions"], &target["dimension"]);
                let el = target["element"].as_str().unwrap_or_default();
                dim["elements"].as_object().and_then(|m| m.iter().find(|(n, _)| normalise(n) == normalise(el)).map(|(_, v)| v.clone()))
                    .filter(|v| !v.is_null()).unwrap_or_else(|| json!({}))
            }
        };
        let mut change = Map::new();
        for (k, v) in given {
            match k {
                "description" | "unit" => {
                    change.insert(k.into(), if v.as_str() == Some("") { Value::Null } else { v.clone() });
                }
                "default" | "display_alias" | "closed_through" => {
                    let text = v.as_str().unwrap_or_default();
                    let meta: &crate::meta::Meta = self.sandbox_meta(si);
                    let dm = meta.dimensions.iter().find(|d| normalise(&d.name) == normalise(target["dimension"].as_str().unwrap_or_default()) && !d.deleted).unwrap();
                    let value = if text.is_empty() {
                        Value::Null
                    } else if k == "default" || k == "closed_through" {
                        json!(dm.elements[Self::resolve(dm, text)? as usize].name)
                    } else {
                        let names: Vec<String> = dm.attributes.iter().filter(|a| a.1 == "alias" && !dm.attr_gone(&a.0)).map(|a| a.0.clone()).collect();
                        let Some(hit) = names.iter().find(|n| normalise(n) == normalise(text)).cloned() else {
                            return Err(api_err(format!("Dimension '{}' has no alias attribute '{text}'.", dm.name), if names.is_empty() { vec!["(no alias attributes)".into()] } else { names },
                                               "Name one of its alias attributes, or declare one with add_attribute kind alias."));
                        };
                        json!(hit)
                    };
                    change.insert(k.into(), value);
                }
                "type" | "default_type" => {
                    change.insert(k.into(), self.new_type(si, &target, k, v.as_str().unwrap_or_default())?);
                }
                "format" | "default_format" => {
                    change.insert(k.into(), self.new_format(si, &target, v.as_str().unwrap_or_default())?);
                }
                "type_dimensions" => {
                    change.insert(k.into(), self.new_type_dimensions(si, &target, v)?);
                }
                "aliases" => {
                    let list = v.as_array().filter(|a| a.iter().all(|x| x.is_string()));
                    let Some(list) = list else {
                        return Err(api_err(format!("aliases must be a list of names to add, not {}.", crate::write::py_repr(v)), vec!["aliases".into()],
                                           r#"Write aliases like ["Rev", "4000"]."#));
                    };
                    let mut have: Vec<Value> = holder["aliases"].as_array().cloned().unwrap_or_default();
                    for a in list {
                        let key = normalise(a.as_str().unwrap());
                        if !have.iter().any(|x| normalise(x.as_str().unwrap_or_default()) == key) {
                            have.push(a.clone());
                        }
                    }
                    change.insert("aliases".into(), Value::Array(have));
                }
                _ => {
                    let Some(m) = v.as_object() else {
                        return Err(api_err(format!("settings must be an object of setting to value, not {}.", crate::write::py_repr(v)), vec!["settings".into()],
                                           r#"Write settings like {"max_new_spread_cells": 5000}."#));
                    };
                    let mut merged = holder["settings"].as_object().cloned().unwrap_or_default();
                    for (sk, sv) in m {
                        merged.insert(sk.clone(), sv.clone());
                    }
                    change.insert("settings".into(), Value::Object(merged));
                }
            }
        }
        let mut op = json!({"op": "set_metadata", "target": target, "set": change});
        if round {
            op["round"] = json!(true);
        }
        if clear {
            op["clear"] = json!(true);
        }
        // Without a rebuild only where the sandbox sees the base's model as it is now: a rebuild
        // also brings a sandbox's own model up to the base (structure changes since it branched),
        // so there it still rebuilds.
        let current = match self.sandboxes[si].side {
            None => true,
            Some(id) => self.sides[&id].doc.is_some() && self.structure_since(self.sandboxes[si].base_version).is_empty(),
        };
        if is_label_op(&op) && current {
            if self.planning {
                return Err(deferred()); // the plan pass changes nothing; with no rebuild to plan, the call runs as it is
            }
            self.set_label(si, &mut op); // no number can change: no rebuild (fix 2)
        } else {
            self.restructure(si, &mut op)?;
        }
        let mut result = json!({"context": self.context(None, Some(&sid))?, "changes": [op],
                                "note": format!("Set in sandbox {sid}: describe_model and reads in this sandbox show it; commit_sandbox makes it part of the model.")});
        if let Some(w) = self.untyped_warning(si, &op) {
            result["warnings"] = json!([w]);
        }
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    // ----- restructure_cube (docs/cube-restructure.md) ------------------------------------------
    /// api.py restructure_cube. Built so far: order, the order people and agents see a cube's
    /// dimensions in, recorded as a set_metadata of the cube's "order" (a label: no rebuild); and
    /// add (Dec 6), a dimension whose one element takes the cube's cells, with other cubes'
    /// rules reading the cube pinned to read what they read (a rebuild).
    pub fn restructure_cube(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        let Some(c) = args.get("cube").filter(|v| !v.is_null()) else {
            return Err(api_err("Name the cube to restructure.", vec!["cube".into()],
                               r#"Pass cube, for example {"cube": "Sales", "steps": [{"order": ["Version", "Month", "Product"]}]}."#));
        };
        let meta = self.sandbox_meta(si);
        let ci = meta.cubes.iter().position(|x| normalise(&x.name) == normalise(&as_str(c)) && x.kind != "input" && !x.deleted).ok_or_else(|| {
            model_err(format!("There is no cube '{}'.", as_str(c)),
                      meta.cubes.iter().filter(|x| x.kind != "input" && !x.deleted).map(|x| x.name.clone()).collect(), "Use one of the model's cubes.")
        })?;
        let cube = &meta.cubes[ci];
        let name = cube.name.clone();
        if cube.kind != "model" {
            return Err(api_err(format!("Cube '{name}' is {} {} cube, which niisa builds; only a model's own cubes can be restructured.",
                                       if cube.kind == "attribute" { "an" } else { "a" }, cube.kind), vec![], "Restructure a cube the model declares."));
        }
        let kinds = ["add", "remove", "replace", "order"];
        let steps = args.get("steps").and_then(|s| s.as_array()).filter(|a| !a.is_empty() && a.iter().all(|x| x.is_object()));
        let Some(steps) = steps else {
            let given = args.get("steps").cloned().unwrap_or(Value::Null);
            return Err(api_err(format!("steps must be a list of steps, not {}.", crate::write::py_repr(&given)), vec!["order".into()],
                               r#"Write steps like [{"order": ["Version", "Month", "Product"]}]."#));
        };
        let mut own: Vec<String> = cube.dims.iter().map(|&d| meta.dimensions[d].name.clone()).collect();
        let mut shown: Vec<String> = cube.shown_dims().iter().map(|&d| meta.dimensions[d].name.clone()).collect();
        let mut ops: Vec<Value> = Vec::new();
        let mut notes: Vec<String> = Vec::new();
        let mut added: Vec<Value> = Vec::new();
        let mut removed: Vec<Value> = Vec::new();
        let stored: Vec<String> = own.clone();
        let mut settled = shown.clone(); // the order as the operations so far leave it
        let settle = |ops: &mut Vec<Value>, shown: &Vec<String>, settled: &mut Vec<String>, own: &Vec<String>| {
            if shown != settled {
                ops.push(json!({"op": "set_metadata", "target": {"cube": name}, "set": {"order": if shown == own { Value::Null } else { json!(shown) }}}));
                *settled = shown.clone();
            }
        };
        for step in steps {
            let m = step.as_object().unwrap();
            let present: Vec<&str> = kinds.iter().copied().filter(|k| m.contains_key(*k)).collect();
            if present.len() != 1 {
                return Err(api_err(format!("Each step is one of add, remove, replace or order: {}.", crate::write::py_repr(step)),
                                   kinds.map(String::from).to_vec(), r#"Write a step like {"order": ["Version", "Month", "Product"]}."#));
            }
            if present[0] == "add" {
                settle(&mut ops, &shown, &mut settled, &own);
                let (op, note, info) = restructure_add::<K>(self.sandbox_meta(si), &name, &own, &shown, m)?;
                own.push(op["dimension"].as_str().unwrap_or_default().to_string());
                shown = match op["order"].as_array() {
                    Some(o) => o.iter().map(|x| x.as_str().unwrap_or_default().to_string()).collect(),
                    None => { let mut v = shown.clone(); v.push(op["dimension"].as_str().unwrap_or_default().to_string()); v }
                };
                settled = shown.clone();
                ops.push(op);
                notes.push(note);
                added.push(info);
                continue;
            }
            if present[0] == "remove" {
                if !added.is_empty() || !removed.is_empty() || own != stored {
                    return Err(api_err("A remove step goes in a call of its own for now, after any add or other remove has been made with restructure_cube.",
                                       vec!["remove".into()], "Call restructure_cube again for the remove."));
                }
                settle(&mut ops, &shown, &mut settled, &own);
                let (op, note, info) = self.restructure_remove(si, ci, m)?;
                let gone = normalise(op["dimension"].as_str().unwrap_or_default());
                own.retain(|n| normalise(n) != gone);
                shown.retain(|n| normalise(n) != gone);
                settled = shown.clone();
                ops.push(op);
                notes.push(note);
                removed.push(info);
                continue;
            }
            if present[0] != "order" {
                return Err(api_err(format!("{} is not built yet; restructure_cube takes add, remove (keep a leaf, or sum) and order steps so far.", present[0]),
                                   vec!["add".into(), "remove".into(), "order".into()],
                                   "Add a dimension with add, take one out with remove, reorder with order. To change the dimensions otherwise for now: add_cube, export, then load_data."));
            }
            shown = restructure_order(&name, &own, &m["order"])?;
        }
        settle(&mut ops, &shown, &mut settled, &own);
        if ops.is_empty() {
            return Ok(json!({"context": self.context(None, Some(&sid))?, "changes": [], "order": shown,
                             "note": format!("Cube '{name}' shows its dimensions in that order already; nothing changed.")}));
        }
        if added.is_empty() && removed.is_empty() {
            let mut op = ops.remove(0);
            let current = match self.sandboxes[si].side {
                None => true,
                Some(id) => self.sides[&id].doc.is_some() && self.structure_since(self.sandboxes[si].base_version).is_empty(),
            };
            if current {
                if self.planning {
                    return Err(deferred());
                }
                self.set_label(si, &mut op);
            } else {
                self.restructure(si, &mut op)?;
            }
            let result = json!({"context": self.context(None, Some(&sid))?, "changes": [op], "order": shown,
                                "note": format!("In sandbox {sid}, cube '{name}' shows its dimensions in this order: describe_model, export and the Explorer follow it. \
                                                 Cells, rules and calls name dimensions, not positions, so none changes. commit_sandbox makes it part of the model.")});
            if let Some(k) = op_id {
                self.sandboxes[si].work_mut().ops.insert(k, result.clone());
            }
            return Ok(result);
        }
        let before = self.source.as_ref().map(|src| document_with(src, &self.sandboxes[si].structure));
        let mut all: Vec<Value> = self.sandboxes[si].structure.iter().map(without_was).collect();
        all.extend(ops.iter().map(without_was));
        self.restructure_ops(si, all, false)?;
        let n = ops.len();
        let done = &self.sandboxes[si].structure;
        for (op, d) in ops.iter_mut().zip(&done[done.len() - n..]) {
            op["was"] = d["was"].clone();
        }
        let mut result = json!({"context": self.context(None, Some(&sid))?, "changes": ops, "order": shown});
        if !added.is_empty() {
            result["dimensions_added"] = json!(added);
        }
        if !removed.is_empty() {
            result["dimensions_removed"] = json!(removed);
        }
        if let (Some(before), Some(src)) = (before, self.source.as_ref()) {
            let after = document_with(src, &self.sandboxes[si].structure);
            let empty = vec![];
            let (bc, ac) = (before["cubes"].as_array().unwrap_or(&empty), after["cubes"].as_array().unwrap_or(&empty));
            let mut rewritten = Vec::new();
            for (cb, ca) in bc.iter().zip(ac) {
                for (rb, ra) in cb["rules"].as_array().unwrap_or(&empty).iter().zip(ca["rules"].as_array().unwrap_or(&empty)) {
                    let (tb, ta) = (rule_text(rb), rule_text(ra));
                    if tb != ta {
                        rewritten.push(json!({"cube": ca["name"], "rule": rule_name(ra), "was": tb, "now": ta}));
                    }
                }
            }
            if !rewritten.is_empty() {
                result["rules_rewritten"] = json!(rewritten);
            }
        }
        let meta = self.sandbox_meta(si);
        if let Some(nc) = meta.cubes.iter().find(|x| normalise(&x.name) == normalise(&name) && x.kind == "model") {
            if !nc.rules.is_empty() && !added.is_empty() {
                let covers: Vec<Value> = added.iter().map(|x| x["dimension"].clone()).collect();
                result["rules_area_grown"] = Value::Array(nc.rules.iter().enumerate().map(|(i, t)| {
                    json!({"rule": rule_name(&json!(t)).unwrap_or_else(|| (i + 1).to_string()), "now_covers": covers})
                }).collect());
            }
        }
        let mut others = Vec::new();
        for (j, o) in self.sandboxes.iter().enumerate() {
            if j == si {
                continue;
            }
            let model = &self.eng(Some(o.overlay)).model;
            let n = o.work().writes.iter().filter(|(k, _)| model.cubes.get(k.0).is_some_and(|x| normalise(&x.name) == normalise(&name))).count();
            if n > 0 {
                others.push(json!({"sandbox": o.id, "writes": n}));
            }
        }
        if !others.is_empty() {
            result["other_sandboxes"] = json!(others);
            notes.push(if removed.is_empty() {
                "Other open sandboxes write to this cube: once this commits, their writes go to the same element when they refresh or commit.".into()
            } else {
                "Other open sandboxes write to this cube: once this commits, their writes on the kept element move with it when they refresh or commit, \
                 and their writes on the others are dropped and listed (writes_dropped).".into()
            });
        }
        notes.push(format!("In sandbox {sid}, cube '{name}' shows its dimensions as {}.", shown.join(", ")));
        notes.push("commit_sandbox makes it part of the model; undo_structure takes it back.".into());
        result["note"] = json!(notes.join(" "));
        self.sandboxes[si].work_mut().validated = None;
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// restructure_cube remove with keep (Dec 7; api.py _restructure_remove): the operation, the
    /// sentence the answer says about it, and what it kept and dropped. Rules naming the kept
    /// leaf lose that item; any other use of the dimension refuses the step, listed.
    fn restructure_remove(&self, si: usize, ci: usize, step: &Map<String, Value>) -> Res<(Value, String, Value)> {
        let meta = self.sandbox_meta(si);
        let cube = &meta.cubes[ci];
        let cname = cube.name.clone();
        let extra: Vec<&str> = step.keys().map(|k| k.as_str()).filter(|k| !["remove", "keep", "round"].contains(k)).collect();
        if !extra.is_empty() {
            return Err(api_err(format!("A remove step takes remove, keep and round, not {}.", extra.join(", ")),
                               vec!["remove".into(), "keep".into(), "round".into()],
                               r#"Write a remove step like {"remove": "Scenario", "keep": "Base"}, or {"remove": "Channel", "keep": "sum"}."#));
        }
        let own: Vec<String> = cube.dims.iter().map(|&d| meta.dimensions[d].name.clone()).collect();
        let given = &step["remove"];
        let Some(p) = given.as_str().and_then(|g| own.iter().position(|n| normalise(n) == normalise(g))) else {
            return Err(api_err(format!("Cube '{cname}' has no dimension {} to remove.", crate::write::py_repr(given)), own, "Name one of the cube's dimensions."));
        };
        let dim = &meta.dimensions[cube.dims[p]];
        let dname = dim.name.clone();
        if own.len() == 1 {
            return Err(api_err(format!("'{dname}' is the only dimension of cube '{cname}'; a cube keeps at least one."), vec![],
                               "Add the dimension the cube should have first, or delete the cube (delete_cube)."));
        }
        let name_of = |e: u32| dim.elements[e as usize].name.clone();
        let is_total = |e: u32| !dim.elements[e as usize].children.is_empty();
        let leaves: Vec<String> = dim.live().into_iter().filter(|&e| !is_total(e)).map(name_of).collect();
        let keep = step.get("keep").filter(|k| !k.is_null());
        let summing = keep.is_none_or(|k| k.as_str().is_some_and(|x| normalise(x) == "sum"));
        let rounding = match step.get("round") {
            None => false,
            Some(Value::Bool(b)) => *b,
            Some(other) => return Err(api_err(format!("round is true or false, not {}.", crate::write::py_repr(other)),
                                              vec!["true".into(), "false".into()], "Pass round: true to round sums to the cells' decimals.")),
        };
        if rounding && !summing {
            return Err(api_err("round goes with keep: sum (a kept leaf's cells keep their values).", vec!["sum".into()], "Leave round out, or pass keep: sum."));
        }
        let e = if summing {
            // Dec 8: the total a read that leaves the dimension out looks at, so readers see the same
            let read = Api::<K>::default_element_of(dim);
            match read {
                Some(t) if is_total(t) => t,
                _ => {
                    let why = match read {
                        Some(r) => format!("a read that leaves it out looks at '{}', a leaf", name_of(r)),
                        None => "it has no one top element to sum into".to_string(),
                    };
                    return Err(api_err(format!("Removing '{dname}' with keep sum needs a total to sum the cells into, and {why}."),
                                       leaves.iter().take(20).cloned().collect(),
                                       format!(r#"Pass keep, the leaf whose cells the cube keeps: {{"remove": "{dname}", "keep": "{}"}}."#,
                                               leaves.first().map(|x| x.as_str()).unwrap_or("..."))));
                }
            }
        } else {
            let keep = keep.unwrap();
            let Some(e) = keep.as_str().and_then(|k| dim.id_of(k)).filter(|&e| !dim.elements[e as usize].deleted) else {
                return Err(api_err(format!("{} is not an element of '{dname}'.", crate::write::py_repr(keep)), leaves.iter().take(20).cloned().collect(),
                                   "Give keep as a leaf of the dimension, or sum."));
            };
            e
        };
        let ename = name_of(e);
        if is_total(e) && !summing {
            return Err(api_err(format!("'{ename}' is a total of '{dname}': keep names the leaf whose cells stay; keep sum sums them into \
                                        the total a read without '{dname}' looks at ('{}').", Api::<K>::default_name(dim).unwrap_or_default()),
                               dim.leaves_under(e).iter().take(20).map(|x| name_of(x.0)).collect(), "Give keep as a leaf, or sum."));
        }
        if summing {
            if cube.type_dims.contains(&p) {
                return Err(api_err(format!("Cube '{cname}' takes its cells' types from '{dname}', so their sums would have no one type."), vec![],
                                   format!("Remove '{dname}' from the cube's type_dimensions first (set_metadata), or keep a leaf.")));
            }
            let sb = &self.sandboxes[si];
            let model = &self.eng(Some(sb.overlay)).model;
            let mine: Vec<usize> = model.cube_index(&cname).into_iter()
                .flat_map(|rc| std::iter::once(rc).chain((0..model.cubes.len()).filter(move |&x| model.cubes[x].held_of == Some(rc)))).collect();
            let own: Vec<String> = sb.work().writes.iter().filter(|(k, _)| mine.contains(&k.0))
                .map(|(k, _)| k.1.iter().enumerate().map(|(q, &x)| model.dim(k.0, q).names[x as usize].clone()).collect::<Vec<_>>().join(", ")).collect();
            if !own.is_empty() {
                let n = own.len();
                return Err(api_err(format!("This sandbox has {n} write{} to cube '{cname}'; a remove with keep sum sums the base's cells.", if n != 1 { "s" } else { "" }),
                                   own.into_iter().take(10).collect(), "Commit or discard those writes first (or make the remove in a sandbox of its own)."));
            }
            if sb.structure.iter().any(|op| (op["op"] == "add_cube_dimension" || op["op"] == "remove_cube_dimension")
                                       && normalise(op["cube"].as_str().unwrap_or_default()) == normalise(&cname)) {
                return Err(api_err(format!("Cube '{cname}' already gained or lost a dimension in this sandbox; a remove with keep sum goes in a sandbox of its own."),
                                   vec![], "Commit this sandbox first, then remove in a new one."));
            }
        }
        let doc = match self.source.as_ref() {
            Some(src) => document_with(src, &self.sandboxes[si].structure.iter().map(without_was).collect::<Vec<_>>()),
            None => Value::Null,
        };
        let (rules, problems) = crate::compile::remove_check(&doc, &cname, &dname, &ename).map_err(from_compile)?;
        if !problems.is_empty() {
            let n = problems.len();
            return Err(api_err(format!("{n} rule{s} or subset{s} of the model depend{v} on '{dname}' of cube '{cname}' in a way that has no meaning once it is gone from the cube.",
                                       s = if n != 1 { "s" } else { "" }, v = if n == 1 { "s" } else { "" }),
                               problems.into_iter().take(20).collect(),
                               format!("Change or delete those first in this sandbox (save_rule and save_subset; delete: true deletes), then remove again. \
                                        Rules that name '{ename}' alone are rewritten without it.")));
        }
        let ov = Some(self.sandboxes[si].overlay);
        let engine = self.eng(ov);
        let model = &engine.model;
        if summing {
            let weights: HashMap<u32, crate::num::Q> = dim.leaves_under(e).iter().copied().collect();
            let (mut made, mut summed, mut outside) = (0usize, 0usize, 0usize);
            let (mut texts, mut decimals) = (Vec::new(), Vec::new());
            if let Some(rc) = model.cube_index(&cname) {
                for x in std::iter::once(rc).chain((0..model.cubes.len()).filter(|&x| model.cubes[x].held_of == Some(rc))) {
                    let all: Vec<Vec<bool>> = (0..model.ndims(x)).map(|q| vec![true; model.dim(x, q).names.len()]).collect();
                    let mut list = engine.cells_where(ov, x, &all).map_err(internal_err)?;
                    if !model.cubes[x].rules.is_empty() {
                        list.retain(|(c, _)| model.winning(x, c, true).is_none());
                    }
                    let label = |c: &[u32], skip: Option<usize>| format!("{}: {}", model.cubes[x].name,
                        c.iter().enumerate().filter(|(q, _)| Some(*q) != skip).map(|(q, &v)| model.dim(x, q).names[v as usize].clone()).collect::<Vec<_>>().join(", "));
                    let out = sum_over(model, x, p, &weights, &list, &self.text.cells(ov, x), rounding, &label)?;
                    made += out.sums.len();
                    summed += out.summed;
                    outside += out.outside;
                    texts.extend(out.texts);
                    decimals.extend(out.decimals);
                }
            }
            for (found, what, fix) in [(texts, "hold text, which cannot be summed", "Clear them first (write_cells with an empty value), or keep a leaf."),
                                       (decimals, "would sum to more decimals than their type holds",
                                        "Pass round: true to round the sums to the cells' decimals (half away from zero), or keep a leaf.")] {
                if !found.is_empty() {
                    let n = found.len();
                    return Err(api_err(format!("{n} cell{} of cube '{cname}' {what}.", if n != 1 { "s" } else { "" }), found.into_iter().take(10).collect(), fix));
                }
            }
            let mut op = json!({"op": "remove_cube_dimension", "cube": cname, "dimension": dname, "keep": ename, "sum": true, "rules": rules});
            if rounding {
                op["round"] = json!(true);
            }
            let plural = |n: usize| if n != 1 { "s" } else { "" };
            let note = format!("Cube '{cname}' sums its {summed} input cell{} over '{dname}' into {made} cell{}, each the total '{ename}' showed{}{}. \
                                Rules on the cube are worked out again on the sums: a rule that is not a sum of its parts (a price times a quantity) \
                                can give other values than its total did. Reverting or restoring past this commit brings the cells back as they were.",
                               plural(summed), plural(made), if rounding { " (rounded to the cells' decimals)" } else { "" },
                               if outside > 0 { format!("; {outside} on leaves outside '{ename}' are dropped") } else { String::new() });
            let info = json!({"dimension": dname, "summed_into": ename, "cells_summed": summed, "cells_made": made, "cells_dropped": outside});
            return Ok((op, note, info));
        }
        let (mut kept, mut dropped) = (0usize, 0usize);
        if let Some(rc) = model.cube_index(&cname) {
            let cubes: Vec<usize> = std::iter::once(rc).chain((0..model.cubes.len()).filter(|&x| model.cubes[x].held_of == Some(rc))).collect();
            for &x in &cubes {
                let all: Vec<Vec<bool>> = (0..model.ndims(x)).map(|q| vec![true; model.dim(x, q).names.len()]).collect();
                let mut list = engine.cells_where(ov, x, &all).map_err(internal_err)?;
                if !model.cubes[x].rules.is_empty() {
                    list.retain(|(c, _)| model.winning(x, c, true).is_none());
                }
                let texts = self.text.cells(ov, x);
                for c in list.iter().map(|(c, _)| c).chain(texts.iter().map(|(c, _)| c)) {
                    if c[p] == e { kept += 1 } else { dropped += 1 }
                }
            }
        }
        let op = json!({"op": "remove_cube_dimension", "cube": cname, "dimension": dname, "keep": ename, "rules": rules});
        let note = format!("Cube '{cname}' keeps its {kept} input cell{} on '{ename}' of '{dname}' and drops {dropped} on its other elements; \
                            reverting or restoring past this commit brings them back.", if kept != 1 { "s" } else { "" });
        let info = json!({"dimension": dname, "kept": ename, "cells_kept": kept, "cells_dropped": dropped});
        Ok((op, note, info))
    }

    /// 8b.2 (api.py _new_type): a type set_metadata gives, checked: numeric types change freely
    /// (values kept, or rounded with round); text comes later; "" takes an element's type away.
    fn new_type(&self, si: usize, target: &Value, key: &str, value: &str) -> Res<Value> {
        let _ = (si, target);
        if value.is_empty() && key == "type" {
            return Ok(Value::Null);
        }
        let Some((name, kind)) = crate::compile::type_of(value) else {
            return Err(api_err(format!("'{value}' is not a type."), ["fixed(2)", "fixed(4)", "fixed(8)", "float"].map(String::from).to_vec(),
                               "Name a type such as fixed(4) (four decimals) or float."));
        };
        if key == "default_type" {
            if kind != "fixed" {
                return Err(api_err(format!("A cube's default type must be fixed, not {name}."), ["fixed(2)", "fixed(4)", "fixed(8)"].map(String::from).to_vec(),
                                   "Give the cube a fixed default, and type ratio elements float individually."));
            }
            return Ok(json!(name));
        }
        Ok(json!(name))
    }

    /// An element's type that sets no cell's type: no cube lists its dimension in type_dimensions
    /// (Dec 5: set_metadata answered "set" and nothing changed). Names the cubes and the fix.
    /// api.py _new_format: an element's format or a cube's default format (docs/display-formats.md),
    /// checked; "" clears it. A format on a dimension no cube takes types and formats from would
    /// show on no cell, so it is refused, naming the cubes that use the dimension.
    fn new_format(&self, si: usize, target: &Value, text: &str) -> Res<Value> {
        if text.is_empty() {
            return Ok(Value::Null);
        }
        if let Some(problem) = crate::formats::format_problem(text) {
            return Err(api_err(problem, crate::formats::options(), crate::formats::FORMAT_SUGGESTION));
        }
        let (Some(dname), Some(el)) = (target["dimension"].as_str(), target["element"].as_str()) else { return Ok(json!(text)) };
        let meta: &crate::meta::Meta = self.sandbox_meta(si);
        let di = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(dname) && !d.deleted).unwrap();
        let cubes: Vec<&crate::meta::CubeMeta> = meta.cubes.iter().filter(|c| c.kind == "model" && !c.deleted && c.dims.contains(&di)).collect();
        if cubes.iter().any(|c| c.type_dims.iter().any(|&p| c.dims[p] == di)) {
            return Ok(json!(text));
        }
        let dname = &meta.dimensions[di].name;
        if cubes.is_empty() {
            return Err(api_err(format!("No cube uses '{dname}' yet, so a format on '{el}' would show on no cell."), vec!["type_dimensions".into()],
                               format!("Set the format once a cube lists '{dname}' in its type_dimensions.")));
        }
        let names: Vec<String> = cubes.iter().map(|c| c.name.clone()).collect();
        let quoted: Vec<String> = names.iter().map(|n| format!("'{n}'")).collect();
        Err(api_err(format!("No cube takes formats from '{dname}': {} use{} it without listing it in type_dimensions, so a format on '{el}' would show on no cell.",
                            quoted.join(", "), if cubes.len() == 1 { "s" } else { "" }),
                    names, format!(r#"List it first: set_metadata with cube and type_dimensions, e.g. ["{dname}"]; or give the cube a default_format."#)))
    }

    fn untyped_warning(&self, si: usize, op: &Value) -> Option<String> {
        let t = &op["target"];
        let (Some(dname), Some(el)) = (t["dimension"].as_str(), t["element"].as_str()) else { return None };
        if !op["set"].as_object().is_some_and(|m| m.get("type").is_some_and(|v| !v.is_null())) {
            return None;
        }
        let meta: &crate::meta::Meta = match self.sandboxes[si].side { Some(sd) => &self.sides[&sd].meta, None => &self.meta };
        let di = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(dname) && !d.deleted)?;
        let cubes: Vec<&crate::meta::CubeMeta> = meta.cubes.iter().filter(|c| c.kind == "model" && !c.deleted && c.dims.contains(&di)).collect();
        if cubes.iter().any(|c| c.type_dims.iter().any(|&p| c.dims[p] == di)) {
            return None;
        }
        let dname = &meta.dimensions[di].name;
        if cubes.is_empty() {
            return Some(format!("No cube uses '{dname}' yet, so the type of '{el}' sets no cell's type until a cube lists '{dname}' in its type_dimensions."));
        }
        let names: Vec<String> = cubes.iter().map(|c| format!("'{}'", c.name)).collect();
        Some(format!("No cube takes cell types from '{dname}': {} use{} it without listing it in type_dimensions, so the type of '{el}' changes no cell. \
                      To use it: set_metadata with cube and type_dimensions, e.g. [\"{dname}\"].", names.join(", "), if cubes.len() == 1 { "s" } else { "" }))
    }

    /// The dimensions whose elements set a cube's cell types (Dec 5: agents could only give them in
    /// add_cube, so an element's type did nothing on a cube made without them). A list of the cube's
    /// own dimensions, in order, each once; [] takes them away. Cells retype as type changes do.
    fn new_type_dimensions(&self, si: usize, target: &Value, v: &Value) -> Res<Value> {
        let meta: &crate::meta::Meta = match self.sandboxes[si].side { Some(sd) => &self.sides[&sd].meta, None => &self.meta };
        let cname = target["cube"].as_str().unwrap_or_default();
        let cube = meta.cubes.iter().find(|c| normalise(&c.name) == normalise(cname) && !c.deleted).unwrap();
        let own: Vec<String> = cube.dims.iter().map(|&d| meta.dimensions[d].name.clone()).collect();
        let Some(list) = v.as_array().filter(|a| a.iter().all(|x| x.is_string())) else {
            return Err(api_err(format!("type_dimensions must be a list of the cube's dimensions, not {}.", crate::write::py_repr(v)), own,
                               r#"Write type_dimensions like ["Measure"]: the dimensions whose elements' types set a cell's type, first one first; [] for none."#));
        };
        let mut out: Vec<Value> = Vec::new();
        for x in list {
            let name = x.as_str().unwrap();
            let Some(hit) = own.iter().find(|d| normalise(d) == normalise(name)) else {
                return Err(api_err(format!("Cube '{}' has no dimension '{name}'.", cube.name), own.clone(), "Name dimensions of the cube; describe_model lists them."));
            };
            if out.iter().any(|o| o.as_str() == Some(hit.as_str())) {
                return Err(api_err(format!("'{hit}' is in type_dimensions twice."), own.clone(), "Name each dimension once."));
            }
            out.push(json!(hit));
        }
        Ok(if out.is_empty() { Value::Null } else { Value::Array(out) })
    }

    // ----- additions (8a.4) --------------------------------------------------------------------
    // These read names in the sandbox's view (the server enters it); restructure leaves it.

    /// Make a sandbox's structure a whole model document (8a.4b, api.py apply_model_document):
    /// the difference from the sandbox's document, as the structure operations that make it.
    pub fn apply_model_document(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let Some(source) = self.source.clone() else { return Err(Self::no_document()) };
        let want = match args.get("document") {
            Some(d @ Value::Object(_)) => without_null_labels(d),
            _ => return Err(api_err("document must be a model document object.", vec!["document".into()],
                                    "Pass the document describe_model returns with document: true, with your changes made in it.")),
        };
        if want["format"] != source["format"] {
            let base = source["format"].to_string();
            return Err(api_err(format!("The document's format is {}; this model's document has format {base}.", want["format"]), vec!["format".into()],
                               format!("Keep \"format\": {base}, as describe_model with document: true shows it.")));
        }
        let ledger = self.base_ledger();
        let base = crate::compile::parse_model_with(&source, Some(&ledger)).map_err(from_compile)?;
        let plain = crate::compile::parse_model(&want).map_err(from_compile)?;
        let changes = crate::compile::ledger::structure_changes(&base, &plain);
        if !changes.is_empty() {
            let n = changes.len();
            return Err(structure_err(format!("This changes {n} thing{} the committed data depends on; only additions are allowed for now.", if n == 1 { "" } else { "s" }),
                                     changes, "Add new elements, totals, hierarchies, attributes, dimensions and cubes beside the existing ones. Moves, deletes, renames and type changes come with 8b."));
        }
        let target = crate::compile::parse_model_with(&want, Some(&ledger)).map_err(from_compile)?;
        let have = self.sandbox_document(si)?;
        let cur = crate::compile::export_api(&crate::compile::parse_model_with(&have, Some(&ledger)).map_err(from_compile)?);
        let target_api = crate::compile::export_api(&target);
        let ops = document_ops(&have, &want, &cur, &target_api);
        let mut all: Vec<Value> = self.sandboxes[si].structure.iter().map(without_was).collect();
        let kept = all.len();
        all.extend(ops.iter().cloned());
        let made = crate::compile::parse_model_with(&document_with(&source, &all), Some(&ledger)).map_err(from_compile)?;
        let differ = export_differences((&crate::compile::export_api(&made), &crate::compile::export_model(&made)),
                                        (&target_api, &crate::compile::export_model(&target)));
        let sid = self.sandboxes[si].id.clone();
        if !differ.is_empty() {
            let n = differ.len();
            return Err(structure_err(format!("{n} part{} of the document cannot be made as additions to sandbox {sid}'s structure.", if n == 1 { "" } else { "s" }),
                                     differ.into_iter().take(10).collect(),
                                     "Keep those as describe_model with document: true shows them. New elements go under an existing total after an existing child, \
                                      in a new hierarchy, or alone; aliases are only added; undo_structure takes back this sandbox's own changes. \
                                      Reordering, regrouping and removing come with 8b."));
        }
        let result = if ops.is_empty() {
            json!({"context": self.context(None, Some(&sid))?, "changes": [],
                   "note": format!("The document is sandbox {sid}'s structure already; nothing changed.")})
        } else {
            self.restructure_ops(si, all, false)?;
            let n = ops.len();
            json!({"context": self.context(None, Some(&sid))?, "changes": self.sandboxes[si].structure[kept..].to_vec(),
                   "note": format!("Applied in sandbox {sid} as {n} structure change{}: reads and writes in this sandbox see them, undo_structure takes them back one at a time, and commit_sandbox makes them part of the model.", if n == 1 { "" } else { "s" })})
        };
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    fn added(&mut self, si: usize, mut op: Value, note: &str, op_id: Option<String>, extra: Option<(&str, Value)>) -> Res<Value> {
        let sid = self.sandboxes[si].id.clone();
        self.restructure(si, &mut op)?;
        // 8a.5c: not the definition the call just sent (diff_sandbox's structure lists it).
        let mut shown = op;
        if let Some(m) = shown.as_object_mut() {
            m.shift_remove("definition");
        }
        let mut result = json!({"context": self.context(None, Some(&sid))?, "changes": [shown],
                                "note": format!("Added in sandbox {sid}: {note} commit_sandbox makes it part of the model.")});
        if let Some((k, v)) = extra {
            result[k] = v;
        }
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    fn definition_object(value: Option<&Value>, what: &str, example: &str) -> Res<Value> {
        let ok = value.and_then(|v| v.as_object()).and_then(|m| m.get("name")).and_then(|n| n.as_str()).is_some_and(|n| !n.trim().is_empty());
        if !ok {
            return Err(api_err(format!("{what} must be a format 1 {what} object with a name, not {}.", crate::write::py_repr(value.unwrap_or(&Value::Null))),
                               vec!["name".into()], format!("Write {what} like {example}.")));
        }
        Ok(value.unwrap().clone())
    }

    fn joined(s: &str) -> String {
        s.split_whitespace().collect::<Vec<_>>().join(" ")
    }

    pub fn add_dimension(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let definition = Self::definition_object(args.get("dimension"), "dimension",
            r#"{"name": "Product", "hierarchies": {"Products": ["All Products", "  Widgets"]}}"#)?;
        let name = Self::joined(definition["name"].as_str().unwrap());
        if let Some(same) = self.meta.dimensions.iter().find(|d| normalise(&d.name) == normalise(&name) && !d.deleted) {
            return Err(api_err(format!("There is already a dimension '{}'.", same.name), self.meta.dimensions.iter().filter(|d| !d.deleted).map(|d| d.name.clone()).collect(),
                               "Add elements to it with add_elements, or give the new dimension another name."));
        }
        let op = json!({"op": "add_dimension", "dimension": name, "definition": definition});
        self.added(si, op, "no cube uses it until add_cube names it.", op_id, None)
    }

    pub fn add_cube(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let definition = Self::definition_object(args.get("cube"), "cube", r#"{"name": "Sales", "dimensions": ["Product", "Time", "Measure"]}"#)?;
        let name = Self::joined(definition["name"].as_str().unwrap());
        if let Some(same) = self.meta.cubes.iter().find(|c| normalise(&c.name) == normalise(&name) && !c.deleted) {
            return Err(api_err(format!("There is already a cube '{}'.", same.name),
                               self.meta.cubes.iter().filter(|c| c.of.is_none() && !c.deleted).map(|c| c.name.clone()).collect(), "Give the new cube another name."));
        }
        let op = json!({"op": "add_cube", "cube": name, "definition": definition});
        self.added(si, op, "reads, writes and rules in this sandbox see it.", op_id, None)
    }

    pub fn add_attribute(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
        let dname = self.meta.dimensions[di].name.clone();
        let Some(name) = args.get("name").and_then(|n| n.as_str()).filter(|n| !n.trim().is_empty()) else {
            return Err(api_err("Give the attribute a name.", vec!["name".into()], r#"Pass name, like "Currency"."#));
        };
        let name = Self::joined(name);
        // Dec 5: a deleted attribute gives up its name (retirements)
        let existing: Vec<String> = self.meta.dimensions[di].attributes.iter().filter(|a| !self.meta.dimensions[di].attr_gone(&a.0)).map(|a| a.0.clone()).collect();
        if let Some(same) = existing.iter().find(|a| normalise(a) == normalise(&name)) {
            return Err(api_err(format!("Dimension '{dname}' already has attribute '{same}'."), existing.clone(), "Give the new attribute another name."));
        }
        let Some(kind) = args.get("kind").and_then(|k| k.as_str()) else {
            return Err(api_err("Give the attribute's kind.", vec!["text".into(), "alias".into(), "numeric".into(), "date".into()],
                               r#"Pass kind: "text", "alias", "numeric" (with type, such as "fixed(0)") or "date"."#));
        };
        let mut definition = json!({"kind": kind});
        if let Some(t) = args.get("type").filter(|t| !t.is_null()) {
            definition["type"] = t.clone();
        }
        match args.get("description") {
            None | Some(Value::Null) => {}
            Some(Value::String(d)) => {
                if !d.is_empty() {
                    definition["description"] = json!(d);
                }
            }
            Some(other) => return Err(api_err(format!("description must be text, not {}.", crate::write::py_repr(other)), vec!["description".into()],
                                              "Write description as a string.")),
        }
        let op = json!({"op": "add_attribute", "dimension": dname, "attribute": name, "definition": definition});
        let note = format!("write its values to cube '#_{dname}' in this sandbox.");
        self.added(si, op, &note, op_id, None)
    }

    /// A load's new attributes (dimload plan) in one rebuild, as move_many does for moves: each
    /// checked as add_attribute checks it (Nov 28: six new attributes on niisa-retail's Date
    /// took 54 s, a rebuild of the model each, 9 s).
    pub(crate) fn add_attributes_many(&mut self, sid: &str, list: &[Map<String, Value>]) -> Res<()> {
        let si = self.sandboxes.iter().position(|s| s.id == sid).ok_or_else(|| internal_err("no sandbox"))?;
        let mut ops = Vec::with_capacity(list.len());
        let mut seen: Vec<(usize, String)> = Vec::new();
        for args in list {
            let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
            let dname = self.meta.dimensions[di].name.clone();
            let Some(name) = args.get("name").and_then(|n| n.as_str()).filter(|n| !n.trim().is_empty()) else {
                return Err(api_err("Give the attribute a name.", vec!["name".into()], r#"Pass name, like "Currency"."#));
            };
            let name = Self::joined(name);
            let dm = &self.meta.dimensions[di];
            let mut existing: Vec<String> = dm.attributes.iter().filter(|a| !dm.attr_gone(&a.0)).map(|a| a.0.clone()).collect();
            existing.extend(seen.iter().filter(|(d, _)| *d == di).map(|(_, n)| n.clone()));
            if let Some(same) = existing.iter().find(|a| normalise(a) == normalise(&name)) {
                return Err(api_err(format!("Dimension '{dname}' already has attribute '{same}'."), existing.clone(), "Give the new attribute another name."));
            }
            let Some(kind) = args.get("kind").and_then(|k| k.as_str()) else {
                return Err(api_err("Give the attribute's kind.", vec!["text".into(), "alias".into(), "numeric".into(), "date".into()],
                                   r#"Pass kind: "text", "alias", "numeric" (with type, such as "fixed(0)") or "date"."#));
            };
            let mut definition = json!({"kind": kind});
            if let Some(t) = args.get("type").filter(|t| !t.is_null()) {
                definition["type"] = t.clone();
            }
            let op = json!({"op": "add_attribute", "dimension": dname, "attribute": name, "definition": definition});
            ops.extend(self.retirements(si, &op)); // Dec 5: a deleted attribute gives up its name
            ops.push(op);
            seen.push((di, name));
        }
        let mut all: Vec<Value> = self.sandboxes[si].structure.iter().map(without_was).collect();
        all.extend(ops);
        self.restructure_ops(si, all, false)?;
        Ok(())
    }

    /// 8b.1 (api.py rename): rename an element, dimension, cube or attribute in a sandbox;
    /// everything that names it follows, its id and data stay; the undo is the rename back.
    /// api.py move_element (8b): move an element (with what is under it) from one parent to
    /// another, reweight it in place (from = to), share it under a further parent (to only) or
    /// take it out of a parent (from only). Its id and cells stay; totals_changed lists the
    /// totals whose make-up changes.
    /// api.py _move_many: a load's moves (dimload plan: from and to, or to only, with a weight)
    /// in one rebuild. The plan names elements and parents that exist and moves nothing where it
    /// already is; as move_element would, a move under a committed leaf is refused. An element
    /// put under itself is refused when the model compiles.
    pub(crate) fn move_many(&mut self, sid: &str, moves: &[Map<String, Value>]) -> Res<()> {
        let si = self.sandboxes.iter().position(|s| s.id == sid).ok_or_else(|| internal_err("no sandbox"))?;
        let meta: &crate::meta::Meta = self.sandbox_meta(si);
        let want = crate::compile::py_str_pub(moves[0].get("dimension").unwrap_or(&Value::Null));
        let dm = meta.dimensions.iter().find(|d| normalise(&d.name) == normalise(&want) && !d.deleted)
            .ok_or_else(|| api_err(format!("There is no dimension '{want}'."), vec![], "Use one of the model's dimensions; describe_model lists them."))?;
        let dname = dm.name.clone();
        let committed: std::collections::HashSet<String> = self.meta.dimensions.iter().find(|x| normalise(&x.name) == normalise(&dname))
            .map(|bd| bd.live().iter().map(|&b| normalise(&bd.elements[b as usize].name)).collect()).unwrap_or_default();
        let live: Vec<String> = dm.live().iter().map(|&e| dm.elements[e as usize].name.clone()).collect();
        let find = |v: Option<&Value>, what: &str| -> Res<Option<u32>> {
            let Some(v) = v.filter(|v| !v.is_null()) else { return Ok(None) };
            match v.as_str().filter(|n| !n.trim().is_empty()).and_then(|n| dm.find(n)) {
                Some(e) => Ok(Some(e)),
                None => {
                    let shown = crate::compile::py_str_pub(v);
                    let near = closest(&shown, &live, 5);
                    Err(api_err(format!("Dimension '{dname}' has no element '{shown}' ({what})."),
                                if near.is_empty() { live.iter().take(20).cloned().collect() } else { near }, "Name an element of the dimension; search_elements finds one."))
                }
            }
        };
        let name = |e: u32| dm.elements[e as usize].name.clone();
        let mut ops = Vec::with_capacity(moves.len());
        for m in moves {
            let el = find(m.get("element"), "element")?.ok_or_else(|| api_err(format!("Dimension '{dname}' has no element 'None' (element)."), vec![], "Name an element of the dimension; search_elements finds one."))?;
            let frm = find(m.get("from"), "from")?;
            let to = find(m.get("to"), "to")?;
            if let Some(t) = to {
                if dm.elements[t as usize].children.is_empty() && committed.contains(&normalise(&name(t))) {
                    return Err(api_err(format!("'{}' is a leaf; putting something under it would make it a total and lose its cells.", name(t)), vec![name(t)],
                                       "Move it under a total. Turning a leaf into a total comes with element type changes."));
                }
            }
            ops.push(json!({"op": "move_element", "dimension": dname, "element": name(el), "from": frm.map(name), "to": to.map(name),
                            "weight": m.get("weight").cloned().unwrap_or(Value::Null), "before": Value::Null}));
        }
        let mut all: Vec<Value> = self.sandboxes[si].structure.iter().map(without_was).collect();
        all.extend(ops);
        self.restructure_ops(si, all, false)?;
        Ok(())
    }

    pub fn move_element(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let meta: &crate::meta::Meta = self.sandbox_meta(si);
        let dims: Vec<String> = meta.dimensions.iter().filter(|d| !d.deleted).map(|d| d.name.clone()).collect();
        let shown = crate::compile::py_str_pub(args.get("dimension").unwrap_or(&Value::Null));
        let di = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(&shown) && !d.deleted).ok_or_else(|| {
            let near = closest(&shown, &dims, 5);
            api_err(format!("There is no dimension '{shown}'."), if near.is_empty() { dims.clone() } else { near },
                    "Use one of the model's dimensions; describe_model lists them.")
        })?;
        let dm = &meta.dimensions[di];
        let dname = dm.name.clone();
        let find = |key: &str, what: &str| -> Res<Option<u32>> {
            let v = args.get(key).filter(|v| !v.is_null());
            let Some(v) = v else { return Ok(None) };
            match v.as_str().filter(|n| !n.trim().is_empty()).and_then(|n| dm.find(n)) {
                Some(e) => Ok(Some(e)),
                None => {
                    let names: Vec<String> = dm.elements.iter().map(|e| e.name.clone()).collect();
                    let shown = crate::compile::py_str_pub(v);
                    let near = closest(&shown, &names, 5);
                    Err(api_err(format!("Dimension '{dname}' has no element '{shown}' ({what})."),
                                if near.is_empty() { names.into_iter().take(20).collect() } else { near }, "Name an element of the dimension; search_elements finds one."))
                }
            }
        };
        let el = find("element", "element")?.ok_or_else(|| api_err(format!("Dimension '{dname}' has no element 'None' (element)."), vec![], "Name an element of the dimension; search_elements finds one."))?;
        let (frm, to) = (find("from", "from")?, find("to", "to")?);
        let name = |e: u32| dm.elements[e as usize].name.clone();
        if frm.is_none() && to.is_none() {
            return Err(api_err("Give from (the parent to take it from), to (the parent to put it under), or both.", vec!["from".into(), "to".into()],
                               "Pass from and to to move it; the same parent in both with weight to reweight it."));
        }
        let parents: Vec<u32> = dm.elements[el as usize].parents.iter().map(|p| p.0).collect();
        if let Some(f) = frm.filter(|f| !parents.contains(f)) {
            let opts: Vec<String> = if parents.is_empty() { vec!["(no parents)".into()] } else { parents.iter().map(|&p| name(p)).collect() };
            return Err(api_err(format!("'{}' is not under '{}' in '{dname}'.", name(el), name(f)), opts,
                               "Name one of its parents as from, or leave from out to add a parent."));
        }
        let same = frm.is_some() && frm == to;
        let weight = args.get("weight").cloned().unwrap_or(Value::Null);
        if !weight.is_null() && crate::compile::parse_weight(&weight, &format!("'{}'", name(el))).is_err() {
            return Err(api_err(format!("Weight {} is not a number or fraction.", crate::write::py_repr(&weight)),
                               ["1", "-1", "0", "0.5", "1/12"].map(String::from).to_vec(), "Give an integer, a decimal or a fraction such as 1/24."));
        }
        let mut before = args.get("before").cloned().unwrap_or(Value::Null);
        let above = |e: u32| -> Vec<u32> {
            let mut out = Vec::new();
            let mut stack: Vec<u32> = dm.elements[e as usize].parents.iter().map(|p| p.0).collect();
            while let Some(p) = stack.pop() {
                if out.contains(&p) {
                    continue;
                }
                out.push(p);
                stack.extend(dm.elements[p as usize].parents.iter().map(|q| q.0));
            }
            out
        };
        // G3: the last child's move out of a total makes it a leaf; keep_value keeps the total's
        // values, as the sandbox read them just before, as its inputs (api.py move_element).
        let keep = args.get("keep_value").filter(|v| !v.is_null());
        if let Some(k) = keep.filter(|k| !k.is_boolean()) {
            return Err(api_err(format!("keep_value must be true or false, not {}.", crate::write::py_repr(k)), vec!["keep_value".into()],
                               "Pass keep_value: true to keep the total's values as its inputs once it is a leaf."));
        }
        let keep = keep == Some(&json!(true));
        let mut kept: Vec<(String, Vec<u32>, crate::dec::Dec)> = Vec::new();
        if keep {
            let Some(f) = frm else {
                return Err(api_err("keep_value goes with from: the total the element leaves, which becomes a leaf.", vec!["from".into()],
                                   "Pass from (the total whose last child this is), or leave keep_value out."));
            };
            let others: Vec<String> = dm.elements[f as usize].children.iter().filter(|c| c.0 != el).map(|c| name(c.0)).collect();
            if same || !others.is_empty() {
                let tail = if others.is_empty() { ".".to_string() } else { format!(" (it has {}).", others.iter().take(5).cloned().collect::<Vec<_>>().join(", ")) };
                return Err(api_err(format!("keep_value is for the last child's move out of a total; '{}' stays a total{tail}", name(f)),
                                   if others.is_empty() { vec![name(f)] } else { others.into_iter().take(20).collect() },
                                   "Move the other children out first, then pass keep_value on the last one's move."));
            }
            kept = self.total_values(si, &dname, dm, f)?;
        }
        // Dec 5 (G2): to may be a leaf holding inputs, which becomes a total: they move to the
        // element (move_to, a leaf) or are cleared (clear), as add_elements under a leaf.
        let move_to = args.get("move_to").filter(|v| !v.is_null());
        let clear = args.get("clear").filter(|v| !v.is_null());
        if (move_to.is_some() || clear.is_some()) && to.is_none() {
            return Err(api_err("move_to and clear go with to: a leaf that becomes a total.", vec!["to".into()],
                               "Pass to (the leaf), with move_to (the element, for the leaf's inputs) or clear: true."));
        }
        if let Some(c) = clear.filter(|c| !c.is_boolean()) {
            return Err(api_err(format!("clear must be true or false, not {}.", crate::write::py_repr(c)), vec!["clear".into()],
                               "Pass clear: true to clear the leaf's inputs."));
        }
        let clear = clear == Some(&json!(true));
        if move_to.is_some() && clear {
            return Err(api_err("Give move_to or clear, not both.", vec!["move_to".into(), "clear".into()], "Move the leaf's inputs to the element, or clear them."));
        }
        let mut move_name: Option<String> = None;
        if let Some(t) = to {
            let leaf = |e: u32| dm.elements[e as usize].children.is_empty();
            if (move_to.is_some() || clear) && !leaf(t) {
                return Err(api_err(format!("'{}' is a total already; move_to and clear are for a leaf that becomes one.", name(t)), vec!["to".into()],
                                   "Leave move_to and clear out when moving under a total."));
            }
            if let Some(m) = move_to {
                if m.as_str().and_then(|n| dm.find(n)) != Some(el) {
                    return Err(api_err(format!("move_to names '{}', which is not the element moved under '{}'.", crate::compile::py_str_pub(m), name(t)),
                                       vec![name(el)], format!("Pass move_to: '{}' to move the leaf's inputs to it, or clear: true.", name(el))));
                }
                if !leaf(el) {
                    return Err(api_err(format!("'{}' is a total, so it cannot hold the leaf's inputs.", name(el)), vec!["clear".into()],
                                       "Move a leaf under it to hold them (add_elements under the leaf, with move_to), or pass clear: true."));
                }
                let written = self.written_on(si, &dname, el);
                if written > 0 {
                    return Err(api_err(format!("This sandbox has written {written} cell{} of '{}'; the leaf's inputs would land among them.",
                                               if written == 1 { "" } else { "s" }, name(el)), vec![name(el)],
                                       "Commit or discard those writes first, then move it with move_to in a sandbox of its own."));
                }
                move_name = Some(name(el));
            }
            if t == el || above(t).contains(&el) {
                return Err(api_err(format!("'{}' is '{}' or under it, so '{}' cannot go under it.", name(t), name(el), name(el)), vec![name(t)],
                                   "Pick a parent that is not below the element."));
            }
            if !same && parents.contains(&t) {
                return Err(api_err(format!("'{}' is already under '{}'.", name(el), name(t)), vec![name(t)],
                                   "Pass from and to both as that parent with weight to reweight it, or pick another parent."));
            }
            if !before.is_null() {
                let kids: Vec<String> = dm.elements[t as usize].children.iter().filter(|c| c.0 != el).map(|c| name(c.0)).collect();
                let want = crate::compile::py_str_pub(&before);
                let Some(b) = kids.iter().find(|k| normalise(k) == normalise(&want)) else {
                    return Err(api_err(format!("'{want}' is not a child of '{}'.", name(t)), kids.into_iter().take(20).collect(),
                                       "Name a child of to as before, or leave it out to put the element last."));
                };
                before = json!(b);
            }
        } else if !before.is_null() || !weight.is_null() {
            return Err(api_err("before and weight need to (where it goes).", vec!["to".into()], "Pass to as well, or leave before and weight out."));
        }
        if same && weight.is_null() && before.is_null() {
            return Err(api_err(format!("Moving '{}' under '{}' where it is already changes nothing.", name(el), name(to.unwrap())), vec!["weight".into(), "before".into()],
                               "Pass weight to reweight it, or before to put it before another child."));
        }
        let el_name = name(el);
        let mut op = json!({"op": "move_element", "dimension": dname, "element": el_name, "from": frm.map(name), "to": to.map(name), "weight": weight, "before": before});
        if let Some(m) = move_name {
            op["move_to"] = json!(m);
        }
        if clear {
            op["clear"] = json!(true);
        }
        if keep {
            op["keep_value"] = json!(true);
        }
        let total = frm.map(name).unwrap_or_default();
        let names_of = |ids: Vec<u32>, dm: &crate::meta::DimMeta| -> std::collections::BTreeSet<String> { ids.into_iter().map(|e| dm.elements[e as usize].name.clone()).collect() };
        let old_above = names_of(above(el), dm);
        let mut old_to = std::collections::BTreeSet::new();
        if same {
            old_to = names_of(above(to.unwrap()), dm);
            old_to.insert(name(to.unwrap()));
        }
        let sid = self.sandboxes[si].id.clone();
        // rule-area report: the ends that may change between leaf and total, and the element
        let ends: Vec<(String, bool)> = [to, frm].into_iter().flatten().map(|x| (name(x), dm.is_leaf(x))).collect();
        let area_names: Vec<String> = ends.iter().map(|x| x.0.clone()).chain(std::iter::once(el_name.clone())).collect();
        let dname = dm.name.clone();
        let areas_before = self.rule_areas(si, &dname, &area_names);
        let mut result = if self.reorders_as_label(si, &op) {
            if self.planning {
                return Err(deferred()); // the plan pass changes nothing; with no rebuild to plan, the call runs as it is
            }
            let mut op = op;
            self.set_label(si, &mut op); // Dec 9: no number can change: no rebuild
            json!({"context": self.context(None, Some(&sid))?, "changes": [op], "note": ""})
        } else {
            self.added(si, op, "", None, None)?
        };
        result["note"] = json!(format!("Moved in sandbox {sid}: its cells stay; totals above its old and new places change; commit_sandbox makes it part of the model."));
        let meta: &crate::meta::Meta = self.sandbox_meta(si);
        let nd = &meta.dimensions[di];
        let el = nd.find(&el_name).unwrap_or(el);
        let mut new_above = Vec::new();
        let mut stack: Vec<u32> = nd.elements[el as usize].parents.iter().map(|p| p.0).collect();
        while let Some(p) = stack.pop() {
            if new_above.contains(&p) {
                continue;
            }
            new_above.push(p);
            stack.extend(nd.elements[p as usize].parents.iter().map(|q| q.0));
        }
        let new_above = names_of(new_above, nd);
        let mut changed: Vec<String> = old_above.symmetric_difference(&new_above).cloned().chain(old_to).collect::<std::collections::BTreeSet<_>>().into_iter().collect();
        changed.sort_by_key(|n| nd.find(n).unwrap_or(u32::MAX));
        let count = changed.len();
        changed.truncate(50);
        result["totals_changed"] = json!(changed);
        if count > 50 {
            result["totals_changed_count"] = json!(count);
        }
        let flipped: Vec<String> = ends.iter().filter(|(n, leaf)| nd.find(n).is_some_and(|x| nd.is_leaf(x) != *leaf)).map(|x| x.0.clone()).collect();
        if !flipped.is_empty() {
            let names: Vec<String> = flipped.into_iter().chain(std::iter::once(el_name.clone())).collect();
            self.report_areas(si, &mut result, &dname, &names, &areas_before);
        }
        if keep {
            let (n, ruled) = match self.keep_values(si, kept) {
                Ok(x) => x,
                Err(e) => {
                    // the move goes with its values, or not at all
                    let mut a = Map::new();
                    a.insert("sandbox".into(), json!(sid));
                    let _ = self.undo_structure(&a);
                    return Err(e);
                }
            };
            let mut note = result["note"].as_str().unwrap_or_default().to_string();
            note.push_str(&format!(" {n} value{} of '{total}', as read just before, {} kept as its inputs (written in this sandbox, so later changes to the element moved do not reach the total).",
                                   if n == 1 { "" } else { "s" }, if n == 1 { "is" } else { "are" }));
            result["values_kept"] = json!(n);
            if ruled > 0 {
                result["values_left_to_rules"] = json!(ruled);
                note.push_str(&format!(" {ruled} more {} calculated by rules once it is a leaf, and left to them.", if ruled == 1 { "is" } else { "are" }));
            }
            result["note"] = json!(note);
        }
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py _report_areas' counts (rule-area report, Dec 5): for the rules of every cube using
    /// dimension `dname` (cubes by name), the cells each covers at each of `names` (api.py
    /// _area_at), as the sandbox's model is now.
    fn rule_areas(&self, si: usize, dname: &str, names: &[String]) -> Vec<(String, String, String, u64)> {
        let eng = self.eng(Some(self.sandboxes[si].overlay));
        let model = &eng.model;
        let meta = self.sandbox_meta(si);
        // A deleted cube or dimension keeps its rules and id but no name reaches it: not reported.
        let Some(d) = model.dims.iter().enumerate().position(|(i, x)| normalise(&x.name) == normalise(dname) && !meta.dimensions[i].deleted) else { return Vec::new() };
        let mut cubes: Vec<usize> = (0..model.cubes.len())
            .filter(|&ci| !meta.cubes[ci].deleted && !model.cubes[ci].rules.is_empty() && model.cubes[ci].dims.contains(&d))
            .collect();
        cubes.sort_by(|a, b| model.cubes[*a].name.cmp(&model.cubes[*b].name));
        let mut out = Vec::new();
        for ci in cubes {
            let at: Vec<usize> = model.cubes[ci].dims.iter().enumerate().filter(|(_, &x)| x == d).map(|(p, _)| p).collect();
            for r in &model.cubes[ci].rules {
                for n in names {
                    let e = meta.dimensions[d].find(n);
                    let cells: u64 = at.iter().map(|&p| area_at(model, ci, r, p, e)).sum();
                    out.push((model.cubes[ci].name.clone(), r.name.clone(), n.clone(), cells));
                }
            }
        }
        out
    }

    /// api.py _report_areas: the rules whose area at `names` changed since `before` (rule_areas
    /// taken before the change), into the answer.
    fn report_areas(&self, si: usize, result: &mut Value, dname: &str, names: &[String], before: &[(String, String, String, u64)]) {
        let was: HashMap<(&str, &str, &str), u64> = before.iter().map(|(c, r, n, x)| ((c.as_str(), r.as_str(), n.as_str()), *x)).collect();
        let found: Vec<Value> = self.rule_areas(si, dname, names).into_iter().filter_map(|(c, r, n, a)| {
            let b = was.get(&(c.as_str(), r.as_str(), n.as_str())).copied().unwrap_or(0);
            (a != b).then(|| json!({"cube": c, "rule": r, "element": n, "cells_before": b, "cells_after": a}))
        }).collect();
        if found.is_empty() {
            return;
        }
        let rules: std::collections::BTreeSet<(String, String)> = found.iter().map(|f| (f["cube"].as_str().unwrap_or_default().to_string(), f["rule"].as_str().unwrap_or_default().to_string())).collect();
        let count = found.len();
        result["rules_area_changed"] = json!(found.into_iter().take(50).collect::<Vec<_>>());
        if count > 50 {
            result["rules_area_changed_count"] = json!(count);
        }
        let mut note = result["note"].as_str().unwrap_or_default().to_string();
        note.push_str(&format!(" The area of {} rule{} changed with it (rules_area_changed: the cells each covers at the element, before and after): check that each still calculates what it should.",
                               rules.len(), if rules.len() == 1 { "" } else { "s" }));
        result["note"] = json!(note);
    }

    /// api.py _total_values (G3): a total's values as the sandbox reads them, at every cell where
    /// an element under it holds a leaf value (input or rule result), by cube name; fixed numbers
    /// only (text and float cells left out), zeros left out.
    fn total_values(&self, si: usize, dname: &str, dm: &crate::meta::DimMeta, total: u32) -> Res<Vec<(String, Vec<u32>, crate::dec::Dec)>> {
        let overlay = self.sandboxes[si].overlay;
        let eng = self.eng(Some(overlay));
        let model = &eng.model;
        let meta: &crate::meta::Meta = self.sandbox_meta(si);
        let Some(d) = model.dims.iter().position(|x| normalise(&x.name) == normalise(dname)) else { return Ok(Vec::new()) };
        let mut leaves: HashSet<u32> = HashSet::new();
        let mut stack = vec![total];
        while let Some(e) = stack.pop() {
            let kids = &dm.elements[e as usize].children;
            if kids.is_empty() {
                leaves.insert(e);
            }
            stack.extend(kids.iter().map(|c| c.0));
        }
        let mut out = Vec::new();
        for ci in 0..model.cubes.len() {
            let at: Vec<usize> = model.cubes[ci].dims.iter().enumerate().filter(|(_, &x)| x == d).map(|(p, _)| p).collect();
            if at.is_empty() || meta.cubes.get(ci).is_none_or(|c| c.kind != "model") {
                continue;
            }
            if at.len() > 1 {
                return Err(api_err(format!("Cube '{}' uses '{}' more than once, so keep_value cannot tell which of its totals to keep.", model.cubes[ci].name, model.dims[d].name),
                                   vec![model.cubes[ci].name.clone()], "Leave keep_value out, and write the values the leaf should hold after the move."));
            }
            let p = at[0];
            let packer = &eng.cubes[ci].packer;
            let mut coords: std::collections::BTreeSet<Vec<u32>> = std::collections::BTreeSet::new();
            for (k, _) in eng.leaf_cells_in(Some(overlay), ci).map_err(internal_err)? {
                let mut c = vec![0u32; model.ndims(ci)];
                k.unpack(packer, &mut c);
                if leaves.contains(&c[p]) {
                    c[p] = total;
                    coords.insert(c);
                }
            }
            for c in coords {
                let t = model.cell_type(ci, &c);
                if t.text || t.float {
                    continue;
                }
                if let Some(crate::api::V::Fixed(raw, scale)) = self.value(Some(overlay), ci, &c) {
                    if raw != 0 {
                        if let Some(crate::dec::Parsed::Finite(x)) = crate::dec::Dec::parse(&crate::num::Fixed(raw, scale).to_string()) {
                            out.push((model.cubes[ci].name.clone(), c, x));
                        }
                    }
                }
            }
        }
        Ok(out)
    }

    /// api.py _keep_values (G3): the kept values written to the total that is now a leaf, under
    /// KEPT, except where a rule calculates the cell; (written, left to rules).
    fn keep_values(&mut self, si: usize, kept: Vec<(String, Vec<u32>, crate::dec::Dec)>) -> Res<(usize, usize)> {
        use crate::api::In;
        let overlay = self.sandboxes[si].overlay;
        let sid = self.sandboxes[si].id.clone();
        let mut by_cube: Vec<(usize, crate::api::Ordered<Option<In>>)> = Vec::new();
        let mut ruled = 0;
        {
            let eng = self.eng(Some(overlay));
            let model = &eng.model;
            let g = eng.overlay_of(Some(overlay));
            for (cname, coord, value) in kept {
                let Some(ci) = model.cubes.iter().position(|c| c.name == cname) else { continue };
                if let Some(ri) = model.winning(ci, &coord, true) {
                    if !eng.stets(g.as_deref(), ci, ri, &coord, true) {
                        ruled += 1;
                        continue;
                    }
                }
                let i = match by_cube.iter().position(|(c, _)| *c == ci) {
                    Some(i) => i,
                    None => {
                        by_cube.push((ci, crate::api::Ordered::default()));
                        by_cube.len() - 1
                    }
                };
                by_cube[i].1.insert((ci, coord), Some(In::Num(value)));
            }
        }
        let mut n = 0;
        for (c, planned) in by_cube {
            n += planned.len();
            self.apply_kept(si, &sid, c, planned)?;
        }
        Ok((n, ruled))
    }

    /// api.py _written_on (G2): how many of a sandbox's own writes land on an element of a dimension.
    fn written_on(&self, si: usize, dname: &str, element: u32) -> usize {
        let model = &self.eng(Some(self.sandboxes[si].overlay)).model;
        let Some(d) = model.dims.iter().position(|x| normalise(&x.name) == normalise(dname)) else { return 0 };
        let special = [crate::api::DELETED, crate::api::RETYPED, crate::api::GROWN].map(|x| json!(x));
        self.sandboxes[si].work().writes.iter().filter(|((ci, k), w)| {
            !special.contains(&w.op_id) && model.cubes.get(*ci).is_some_and(|c| c.dims.iter().enumerate().any(|(p, &x)| x == d && k[p] == element))
        }).count()
    }

    /// api.py delete_element (8b): refused while a rule, subset, link or the default names it,
    /// or when it is a hierarchy's top, the dimension's only element or a total's only child.
    /// Its cells are cleared in the sandbox and counted; it keeps its id, so a revert brings it back.
    /// Dec 26 (option 1, the user Dec 25): a leaf that holds data is deleted in two steps, so the
    /// delete need not rebuild the sandbox's engine from every cell (14 s at 1M elements): its
    /// stored inputs and text cells are cleared through the write path (empty, not zero: only
    /// what reads them is worked out again), then the element, now empty, is deleted as an
    /// empty delete is. Only for a sandbox on the base's engine and current with it, a leaf, no
    /// cube over the dimension with a rule that stets, and up to 10,000 cells. The cells cleared
    /// with their values, or None (then the delete rebuilds, as before). NIISA_NO_FAST_DELETE=1
    /// turns it off; NIISA_REBUILD=1 too.
    fn clear_then_delete(&mut self, si: usize, dim: &str, elem: &str, op: &Value) -> Option<Vec<(crate::api::CellKey, Option<Value>)>> {
        if rebuild_only() || std::env::var("NIISA_NO_FAST_DELETE").is_ok_and(|v| v == "1") {
            return None;
        }
        let sb = &self.sandboxes[si];
        if sb.side.is_some() || sb.base_version != self.version || !sb.structure.is_empty() || sb.work().brought.is_some() {
            if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                eprintln!("derive: delete {dim}:{elem}: rebuilds, the sandbox has its own engine, structure changes or is behind the base");
            }
            return None;
        }
        let overlay = sb.overlay;
        let model = &self.engine.model;
        let say = |why: &str| if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") { eprintln!("derive: delete {dim}:{elem}: rebuilds, {why}") };
        let Some(d) = model.dims.iter().position(|x| normalise(&x.name) == normalise(dim)) else { say("no such dimension"); return None };
        let Some(e) = self.engine.element_by_name(d, elem).map(|e| e as u32) else { say("not found by name"); return None };
        if !model.dims[d].is_leaf[e as usize] {
            say("a total");
            return None;
        }
        let over: Vec<usize> = (0..model.cubes.len()).filter(|&ci| model.cubes[ci].dims.contains(&d)).collect();
        // An input companion's cells (inputs under rule cells that stet) are cleared by writing
        // to its cube at the same cell, which the write path holds there; same dimensions only.
        if over.iter().any(|&ci| model.cubes[ci].held_of.is_some_and(|p| model.cubes[p].dims != model.cubes[ci].dims)) {
            return None;
        }
        let mut cells: Vec<(crate::api::CellKey, Option<Value>)> = Vec::new();
        for &ci in &over {
            let at: Vec<usize> = model.cubes[ci].dims.iter().enumerate().filter(|(_, &x)| x == d).map(|(p, _)| p).collect();
            for &p in &at {
                let keep: Vec<Vec<bool>> = model.cubes[ci].dims.iter().enumerate()
                    .map(|(q, &x)| if q == p { (0..model.dims[x].n()).map(|i| i == e as usize).collect() } else { vec![true; model.dims[x].n()] }).collect();
                for (c, _) in self.engine.cells_where(Some(overlay), ci, &keep).ok()? {
                    // the leaf store holds the cells rules calculate too: inputs are the rest
                    if model.cubes[ci].rules.is_empty() || model.winning(ci, &c, true).is_none() {
                        cells.push(((ci, c), None));
                    }
                }
            }
            for (k, _) in self.text.cells(Some(overlay), ci) {
                if at.iter().any(|&p| k.get(p) == Some(&e)) {
                    cells.push(((ci, k), None));
                }
            }
            if cells.len() > 10_000 {
                if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                    eprintln!("derive: delete {dim}:{elem}: over 10,000 cells to clear");
                }
                return None;
            }
        }
        cells.sort_by(|a, b| a.0.cmp(&b.0));
        cells.dedup_by(|a, b| a.0 == b.0);
        if cells.is_empty() {
            if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                eprintln!("derive: delete {dim}:{elem}: no input to clear");
            }
            return None; // an empty delete takes the derive already
        }
        if self.planning {
            // The plan pass changes nothing: the call runs whole, its clears and the delete then.
            return Some(Vec::new());
        }
        // The delete compiled first, before any cell is cleared: a model that refuses it (a
        // subset of another dimension reading the element, say) refuses it as before, with
        // nothing changed. The delete then takes this compile (Compiled::ahead).
        if !self.retirements(si, op).is_empty() {
            if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                eprintln!("derive: delete {dim}:{elem}: rebuilds, a deleted element gives up its name");
            }
            return None;
        }
        let ops = vec![without_was(op)];
        let log = std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1");
        let compiled = match self.compile_ops_export(&ops) {
            Ok(c) => c,
            Err(e) => {
                if log {
                    eprintln!("derive: delete {dim}:{elem}: does not compile: {}", e.problem);
                }
                return None;
            }
        };
        // Only when no rule is to be calculated again: a rule reading a total the element is
        // under (an allocation, say) is worked out again by the derive one cell at a time, which
        // on the user's sales model took 101 s where the rebuild takes 30 s (Dec 26). Judged
        // from the compile just made, before any cell is cleared.
        let Some(before) = self.engine_export(Some(overlay)) else {
            if log {
                eprintln!("derive: delete {dim}:{elem}: rebuilds, no export of the engine");
            }
            return None;
        };
        let n_dims = compiled.0.dims.len();
        let dirty = dirty_rules(&before, &compiled.3, &compiled.0, &self.engine.model, true, &vec![false; compiled.0.cubes.len()], &vec![false; n_dims]);
        if let Some((ci, ri)) = dirty.iter().enumerate().find_map(|(ci, d)| d.iter().position(|&x| x).map(|ri| (ci, ri))) {
            if log {
                eprintln!("derive: delete {dim}:{elem}: rebuilds, rule {}/{} would be calculated again", compiled.0.cubes[ci].name, compiled.0.cubes[ci].rules[ri].name);
            }
            return None;
        }
        *self.compiled.ahead.lock().unwrap() = Some((ops, self.engine.id, self.version, compiled));
        // The values they had (to put back if the delete then fails), then the clears, a cube at a time.
        let sid = self.sandboxes[si].id.clone();
        for (k, v) in cells.iter_mut() {
            *v = self.value(Some(overlay), k.0, &k.1).map(|x| crate::api::out(Some(x))).filter(|x| !x.is_null());
        }
        let mut by_cube: std::collections::BTreeMap<usize, Vec<Value>> = std::collections::BTreeMap::new();
        for (k, _) in &cells {
            let to = self.engine.model.cubes[k.0].held_of.unwrap_or(k.0);
            by_cube.entry(to).or_default().push(json!({"cell": self.names(to, &k.1), "value": Value::Null}));
        }
        for (ci, list) in by_cube.into_iter().flat_map(|(ci, l)| l.chunks(1000).map(|c| (ci, c.to_vec())).collect::<Vec<_>>()) {
            let args = json!({"sandbox": sid, "cube": self.meta.cubes[ci].name, "cells": list});
            if let Err(e) = self.write_cells(args.as_object().unwrap()) {
                if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                    eprintln!("derive: delete {dim}:{elem}: the clears were refused in {}: {}", self.meta.cubes[ci].name, e.problem);
                }
                self.unclear(si, &cells);
                return None;
            }
        }
        // Marked as a delete's clears (diff_sandbox, history and later replays read them so).
        {
            let held: Vec<Option<usize>> = self.engine.model.cubes.iter().map(|c| c.held_of).collect();
            let w = &mut self.sandboxes[si].work_mut().writes;
            for (k, _) in &cells {
                for c in [Some(k.0), held[k.0]].into_iter().flatten() {
                    if let Some(x) = w.get_mut(&(c, k.1.clone())) {
                        x.op_id = json!(crate::api::DELETED);
                    }
                }
            }
        }
        if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
            eprintln!("derive: delete {dim}:{elem}: {} cells cleared through the write path first", cells.len());
        }
        *self.compiled.cleared_for_delete.lock().unwrap() = Some((sid, normalise(dim), normalise(elem)));
        Some(cells)
    }

    /// clear_then_delete's clears taken back: each cell given the value it had.
    fn unclear(&mut self, si: usize, cells: &[(crate::api::CellKey, Option<Value>)]) {
        let sid = self.sandboxes[si].id.clone();
        let mut by_cube: std::collections::BTreeMap<usize, Vec<Value>> = std::collections::BTreeMap::new();
        for (k, v) in cells {
            let to = self.engine.model.cubes[k.0].held_of.unwrap_or(k.0);
            by_cube.entry(to).or_default().push(json!({"cell": self.names(to, &k.1), "value": v.clone().unwrap_or(Value::Null)}));
        }
        for (ci, list) in by_cube.into_iter().flat_map(|(ci, l)| l.chunks(1000).map(|c| (ci, c.to_vec())).collect::<Vec<_>>()) {
            let args = json!({"sandbox": sid, "cube": self.meta.cubes[ci].name, "cells": list});
            let _ = self.write_cells(args.as_object().unwrap());
        }
    }

    /// Dec 26: whether a revert's put back (`ops`, with the old values `writes`) may bring its
    /// structure back on the derive path with no values, the values then written through the
    /// write path (Api::write_back), as delete_element's clears are (clear_then_delete): only
    /// when the structure alone neither deletes nor grows cells and no rule is to be calculated
    /// again. The put back's compile is kept for its replay (Compiled::ahead).
    pub(crate) fn put_back_fast(&mut self, ops: &[Value], writes: &crate::api::Ordered<crate::api::Write>) -> bool {
        let log = std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1");
        let say = |why: &str| if log { eprintln!("derive: put back rebuilds, {why}") };
        if rebuild_only() || std::env::var("NIISA_NO_FAST_DELETE").is_ok_and(|v| v == "1") || ops.is_empty() || writes.is_empty() {
            return false;
        }
        if writes.len() > 10_000 {
            say("over 10,000 values to put back");
            return false;
        }
        let none = crate::api::Ordered::default();
        if !self.needs_model(ops) || self.deletes_cells(ops, None, &none) || self.grows_cells(ops, None, &none)
            || ops.iter().any(|op| crate::compile::ledger::retypes(op) || op["op"] == "remove_cube_dimension") {
            say("the structure deletes, grows or retypes cells");
            return false;
        }
        if self.engine.model.cubes.iter().any(|c| c.held_of.is_some_and(|p| self.engine.model.cubes[p].dims != c.dims)) {
            say("a companion has other dimensions");
            return false;
        }
        let compiled = match self.compile_ops_export(ops) {
            Ok(c) => c,
            Err(e) => {
                say(&format!("it does not compile: {}", e.problem));
                return false;
            }
        };
        let Some(before) = self.engine_export(None) else {
            say("no export of the engine");
            return false;
        };
        let n_dims = compiled.0.dims.len();
        let dirty = dirty_rules(&before, &compiled.3, &compiled.0, &self.engine.model, true, &vec![false; compiled.0.cubes.len()], &vec![false; n_dims]);
        if let Some((ci, ri)) = dirty.iter().enumerate().find_map(|(ci, d)| d.iter().position(|&x| x).map(|ri| (ci, ri))) {
            say(&format!("rule {}/{} would be calculated again", compiled.0.cubes[ci].name, compiled.0.cubes[ci].rules[ri].name));
            return false;
        }
        *self.compiled.ahead.lock().unwrap() = Some((ops.to_vec(), self.engine.id, self.version, compiled));
        true
    }

    /// put_back_fast's values written into sandbox `si` (keyed in its model), a cube at a time,
    /// marked with the revert's `op_id` as the rebuild marks them.
    pub(crate) fn write_back(&mut self, si: usize, values: &crate::api::Ordered<crate::api::Write>, op_id: &Value) -> Res<()> {
        let sid = self.sandboxes[si].id.clone();
        let meta = self.sandbox_meta(si);
        let held: Vec<Option<usize>> = self.eng(Some(self.sandboxes[si].overlay)).model.cubes.iter().map(|c| c.held_of).collect();
        let mut by_cube: std::collections::BTreeMap<usize, Vec<Value>> = std::collections::BTreeMap::new();
        for (k, w) in values.iter() {
            let to = held[k.0].unwrap_or(k.0);
            by_cube.entry(to).or_default().push(json!({"cell": crate::write::names_in(meta, to, &k.1),
                                                        "value": w.value.as_ref().map_or(Value::Null, |v| v.to_json())}));
        }
        let names: Vec<String> = meta.cubes.iter().map(|c| c.name.clone()).collect();
        // written as a call into the sandbox is: its own model's names (Api::enter)
        self.enter(&sid);
        let mut done = Ok(());
        for (ci, list) in by_cube.into_iter().flat_map(|(ci, l)| l.chunks(1000).map(|c| (ci, c.to_vec())).collect::<Vec<_>>()) {
            let args = json!({"sandbox": sid, "cube": names[ci], "cells": list});
            if let Err(e) = self.write_cells(args.as_object().unwrap()) {
                done = Err(e);
                break;
            }
        }
        self.leave();
        done?;
        let w = &mut self.sandboxes[si].work_mut().writes;
        for (k, _) in values.iter() {
            for c in [Some(k.0), held[k.0]].into_iter().flatten() {
                if let Some(x) = w.get_mut(&(c, k.1.clone())) {
                    x.op_id = op_id.clone();
                }
            }
        }
        if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
            eprintln!("derive: put back: {} values written through the write path", values.len());
        }
        Ok(())
    }

    pub fn delete_element(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let meta: &crate::meta::Meta = self.sandbox_meta(si);
        let dims: Vec<String> = meta.dimensions.iter().filter(|d| !d.deleted).map(|d| d.name.clone()).collect();
        let shown = crate::compile::py_str_pub(args.get("dimension").unwrap_or(&Value::Null));
        let di = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(&shown) && !d.deleted).ok_or_else(|| {
            let near = closest(&shown, &dims, 5);
            api_err(format!("There is no dimension '{shown}'."), if near.is_empty() { dims.clone() } else { near },
                    "Use one of the model's dimensions; describe_model lists them.")
        })?;
        let dm = &meta.dimensions[di];
        let dname = dm.name.clone();
        let given = args.get("element").cloned().unwrap_or(Value::Null);
        let Some(el) = given.as_str().filter(|n| !n.trim().is_empty()).and_then(|n| dm.find(n)) else {
            let names = dm.names();
            let shown = crate::compile::py_str_pub(&given);
            let near = closest(&shown, &names, 5);
            return Err(api_err(format!("Dimension '{dname}' has no element '{shown}'."), if near.is_empty() { names.into_iter().take(20).collect() } else { near },
                               "Name an element of the dimension; search_elements finds one."));
        };
        let name = |e: u32| dm.elements[e as usize].name.clone();
        let el_name = name(el);
        if dm.live().len() == 1 {
            return Err(api_err(format!("'{el_name}' is the only element of '{dname}'."), vec![el_name.clone()], "A dimension keeps at least one element."));
        }
        let mut above = Vec::new();
        let mut stack: Vec<u32> = dm.elements[el as usize].parents.iter().map(|p| p.0).collect();
        while let Some(p) = stack.pop() {
            if above.contains(&p) {
                continue;
            }
            above.push(p);
            stack.extend(dm.elements[p as usize].parents.iter().map(|q| q.0));
        }
        above.sort();
        let totals: Vec<String> = above.iter().take(50).map(|&a| name(a)).collect();
        let is_default = dm.default == Some(el);
        let is_closed = dm.closed_through == Some(el);
        let depends = self.names_it(si, &dname, &el_name, is_default, is_closed);
        if !depends.is_empty() {
            let n = depends.len();
            return Err(structure_err(format!("{n} thing{} '{el_name}', so it cannot be deleted yet.", if n == 1 { " names" } else { "s name" }), depends,
                                     "Change or delete each first (save_rule, save_subset, set the default), then delete it."));
        }
        let before = self.sandboxes[si].work_mut().writes.iter().filter(|(_, w)| w.op_id == json!(crate::api::DELETED)).count();
        let op = json!({"op": "delete_element", "dimension": dname, "element": el_name});
        let sid = self.sandboxes[si].id.clone();
        let fast = self.clear_then_delete(si, &dname, &el_name, &op);
        if self.planning && fast.is_some() {
            return Err(deferred()); // no rebuild recorded: the call runs as it is, not planned
        }
        let res = self.added(si, op.clone(), "", None, None);
        *self.compiled.cleared_for_delete.lock().unwrap() = None;
        *self.compiled.ahead.lock().unwrap() = None;
        let (mut result, fast_cleared) = match (res, fast) {
            (Ok(r), Some(c)) => (r, Some(c)),
            (Ok(r), None) => (r, None),
            (Err(e), None) => return Err(e),
            (Err(_), Some(c)) => {
                // The clears put back, then the delete as before (the rebuild clears them).
                self.unclear(si, &c);
                (self.added(si, op, "", None, None)?, None)
            }
        };
        result["note"] = json!(format!("Deleted in sandbox {sid}: its cells are cleared and its children stay; reverting the commit brings it back; commit_sandbox makes it part of the model."));
        let meta: &crate::meta::Meta = match self.sandboxes[si].side { Some(sd) if self.entered != Some(sd) => &self.sides[&sd].meta, _ => &self.meta };
        let mut by_cube = Map::new();
        let mut n = 0;
        for (k, w) in self.sandboxes[si].work_mut().writes.iter() {
            if w.op_id == json!(crate::api::DELETED) {
                n += 1;
                let c = meta.cubes[k.0].name.clone();
                let was = by_cube.get(&c).and_then(|v| v.as_u64()).unwrap_or(0);
                by_cube.insert(c, json!(was + 1));
            }
        }
        if let Some(c) = &fast_cleared {
            // Dec 26: cleared through the write path before the delete (Api::clear_then_delete).
            n = before + c.len();
            by_cube = Map::new();
            for (k, _) in c {
                let name = meta.cubes.get(k.0).map(|x| x.name.clone()).unwrap_or_default();
                let was = by_cube.get(&name).and_then(|v| v.as_u64()).unwrap_or(0);
                by_cube.insert(name, json!(was + 1));
            }
        }
        result["cells_cleared"] = json!(n - before);
        result["cells_cleared_by_cube"] = Value::Object(by_cube);
        result["totals_changed"] = json!(totals);
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py delete_cube (8b): refused while another cube's rules read it; hidden with its rules
    /// and cells (cells_kept counts its inputs), so a revert brings it back.
    pub fn delete_cube(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        self.enter(&sid);
        let found = self.cube(args.get("cube").unwrap_or(&Value::Null));
        let found = found.map(|c| (c, self.meta.cubes[c].name.clone(), self.meta.cubes[c].kind.clone()));
        self.leave();
        let (c, cname, kind) = found?;
        if kind != "model" {
            return Err(api_err(format!("Cube '{cname}' is {}; it cannot be deleted.", if kind == "link" { "a link" } else { "generated" }), vec![],
                               "Delete a link by changing the model's links; an attribute cube goes with its attributes."));
        }
        let mut depends = Vec::new();
        if let Some(src) = self.source.as_ref() {
            let doc = document_with(src, &self.sandboxes[si].structure);
            let probe = json!({"op": "rename", "kind": "cube", "from": cname, "to": "#_probe\u{0}"});
            if let Ok(model) = crate::compile::parse_model(&doc) {
                for x in doc["cubes"].as_array().into_iter().flatten() {
                    let xn = x["name"].as_str().unwrap_or_default();
                    if normalise(xn) == normalise(&cname) || x["deleted"] == json!(true) {
                        continue;
                    }
                    for r in x["rules"].as_array().into_iter().flatten() {
                        let t = rule_text(r);
                        if crate::compile::rename_rule(&model, &t, xn, &probe) != t {
                            depends.push(format!("rule '{}' of cube '{xn}'", rule_name(r).unwrap_or_default()));
                        }
                    }
                }
            }
        }
        if !depends.is_empty() {
            let n = depends.len();
            return Err(structure_err(format!("{n} rule{} cube '{cname}', so it cannot be deleted yet.", if n == 1 { " reads" } else { "s read" }), depends,
                                     "Change or delete those rules first (save_rule), then delete it."));
        }
        let overlay = self.sandboxes[si].overlay;
        let kept = self.input_cells(Some(overlay))?.get(c).map_or(0, |l| l.len()) + self.text.cells(Some(overlay), c).len();
        let op = json!({"op": "delete_cube", "cube": cname});
        let mut result = self.added(si, op, "", None, None)?;
        result["note"] = json!(format!("Deleted in sandbox {sid}: it is hidden with its rules and cells; reverting the commit brings it back; commit_sandbox makes it part of the model."));
        result["cells_kept"] = json!(kept);
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py save_link (8b): add a link, or replace the one of that name; the hub checks its
    /// source first. Filled once committed.
    pub fn save_link(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let mut definition = Self::definition_object(args.get("link"), "link", r#"{"name": "Payroll", "model": "HR", "cube": "Payroll", "pins": {"Payroll Measure": "Base Salary"}, "map": {"Version": "Version", "Month": "Month"}}"#)?;
        let name = Self::joined(definition["name"].as_str().unwrap_or_default());
        definition["name"] = json!(name);
        let sid = self.sandboxes[si].id.clone();
        self.enter(&sid);
        let same = self.meta.cubes.iter().find(|c| normalise(&c.name) == normalise(&name) && c.kind != "link" && !c.deleted).map(|c| c.name.clone());
        self.leave();
        if let Some(same) = same {
            return Err(api_err(format!("'{same}' already names a cube of this model."), vec![same], "Give the link its own name."));
        }
        let op = json!({"op": "save_link", "link": name, "definition": definition});
        let mut result = self.added(si, op, "", op_id.clone(), None)?;
        result["note"] = json!(format!("Saved in sandbox {sid}: it is filled when committed (in this sandbox it reads empty); rules read it as {name}![...]; commit_sandbox makes it part of the model."));
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py delete_link (8b): refused while rules read it; hidden and filled no more.
    pub fn delete_link(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let doc = self.source.as_ref().map(|src| document_with(src, &self.sandboxes[si].structure)).unwrap_or(Value::Null);
        let names: Vec<String> = doc["links"].as_array().into_iter().flatten().filter(|l| l["deleted"] != json!(true))
            .filter_map(|l| l["name"].as_str().map(String::from)).collect();
        let given = args.get("link").cloned().unwrap_or(Value::Null);
        let Some(name) = given.as_str().and_then(|g| names.iter().find(|n| normalise(n) == normalise(g)).cloned()) else {
            return Err(api_err(format!("There is no link '{}'.", crate::compile::py_str_pub(&given)), if names.is_empty() { vec!["(no links)".into()] } else { names },
                               "Name one of the model's links; describe_model lists them."));
        };
        let mut depends = Vec::new();
        let probe = json!({"op": "rename", "kind": "cube", "from": name, "to": "#_probe\u{0}"});
        if let Ok(model) = crate::compile::parse_model(&doc) {
            for x in doc["cubes"].as_array().into_iter().flatten().filter(|x| x["deleted"] != json!(true)) {
                let xn = x["name"].as_str().unwrap_or_default();
                for r in x["rules"].as_array().into_iter().flatten() {
                    let t = rule_text(r);
                    if crate::compile::rename_rule(&model, &t, xn, &probe) != t {
                        depends.push(format!("rule '{}' of cube '{xn}'", rule_name(r).unwrap_or_default()));
                    }
                }
            }
        }
        if !depends.is_empty() {
            let n = depends.len();
            return Err(structure_err(format!("{n} rule{} link '{name}', so it cannot be deleted yet.", if n == 1 { " reads" } else { "s read" }), depends,
                                     "Change or delete those rules first (save_rule), then delete it."));
        }
        let sid = self.sandboxes[si].id.clone();
        let op = json!({"op": "delete_link", "link": name});
        let mut result = self.added(si, op, "", op_id.clone(), None)?;
        result["note"] = json!(format!("Deleted in sandbox {sid}: it is hidden and filled no more; reverting the commit brings it back; commit_sandbox makes it part of the model."));
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py delete_attribute (8b): refused while a rule, subset or the display_alias uses it;
    /// its values are cleared in the sandbox; it stays declared, hidden.
    pub fn delete_attribute(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        self.enter(&sid);
        let found = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null)).map(|di| {
            let d = &self.meta.dimensions[di];
            (d.name.clone(), d.attributes.iter().filter(|a| !d.attr_gone(&a.0)).map(|a| a.0.clone()).collect::<Vec<_>>(), d.display_alias.clone())
        });
        self.leave();
        let (dname, live, display) = found?;
        let given = args.get("attribute").cloned().unwrap_or(Value::Null);
        let Some(a) = given.as_str().and_then(|g| live.iter().find(|n| normalise(n) == normalise(g)).cloned()) else {
            return Err(api_err(format!("Dimension '{dname}' has no attribute '{}'.", crate::compile::py_str_pub(&given)),
                               if live.is_empty() { vec!["(no attributes)".into()] } else { live }, "Name one of its attributes."));
        };
        let mut depends = Vec::new();
        if display.as_deref().is_some_and(|x| normalise(x) == normalise(&a)) {
            depends.push(format!("the display_alias of '{dname}'"));
        }
        if let Some(src) = self.source.as_ref() {
            let doc = document_with(src, &self.sandboxes[si].structure);
            let probe = json!({"op": "rename", "kind": "attribute", "dimension": dname, "from": a, "to": "#_probe\u{0}"});
            if let Ok(model) = crate::compile::parse_model(&doc) {
                for x in doc["cubes"].as_array().into_iter().flatten().filter(|x| x["deleted"] != json!(true)) {
                    let xn = x["name"].as_str().unwrap_or_default();
                    for r in x["rules"].as_array().into_iter().flatten() {
                        let t = rule_text(r);
                        if crate::compile::rename_rule(&model, &t, xn, &probe) != t {
                            depends.push(format!("rule '{}' of cube '{xn}'", rule_name(r).unwrap_or_default()));
                        }
                    }
                }
            }
            let mut after = doc.clone();
            crate::renames::rename_document(&mut after, &probe);
            let find = |d: &Value| d["dimensions"].as_array().and_then(|ds| ds.iter().find(|x| normalise(x["name"].as_str().unwrap_or_default()) == normalise(&dname))).cloned().unwrap_or(Value::Null);
            let (d0, d1) = (find(&doc), find(&after));
            for (k, v) in d0["subsets"].as_object().into_iter().flatten() {
                if d1["subsets"].get(k) != Some(v) {
                    depends.push(format!("subset '{k}' of '{dname}'"));
                }
            }
            // security step 5a: a grant on the attribute
            for g in d0["grants"].as_array().into_iter().flatten() {
                if g.get("attribute").and_then(Value::as_str).is_some_and(|x| normalise(x) == normalise(&a)) {
                    depends.push(format!("the grant of role '{}' on attribute '{a}'", crate::compile::py_str_pub(g.get("role").unwrap_or(&Value::Null))));
                }
            }
        }
        if !depends.is_empty() {
            let n = depends.len();
            return Err(structure_err(format!("{n} thing{} attribute '{a}' of '{dname}', so it cannot be deleted yet.", if n == 1 { " uses" } else { "s use" }), depends,
                                     "Change or delete those first (save_rule, save_subset, set_metadata display_alias, save_grant), then delete it."));
        }
        let before = self.sandboxes[si].work_mut().writes.iter().filter(|(_, w)| w.op_id == json!(crate::api::DELETED)).count();
        let op = json!({"op": "delete_attribute", "dimension": dname, "attribute": a});
        let mut result = self.added(si, op, "", None, None)?;
        result["note"] = json!(format!("Deleted in sandbox {sid}: its values are cleared and it is hidden; reverting the commit brings it back; commit_sandbox makes it part of the model."));
        let after = self.sandboxes[si].work_mut().writes.iter().filter(|(_, w)| w.op_id == json!(crate::api::DELETED)).count();
        result["cells_cleared"] = json!(after - before);
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py delete_dimension (8b): refused while a cube uses it or a rule or link names it;
    /// hidden with its attribute values (cells_kept), so a revert brings it back.
    pub fn delete_dimension(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        self.enter(&sid);
        let found = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null));
        let info = found.map(|di| {
            let name = self.meta.dimensions[di].name.clone();
            let cubes: Vec<String> = self.meta.cubes.iter().filter(|c| (c.kind == "model" || c.kind == "link") && !c.deleted && c.dims.contains(&di))
                .map(|c| format!("cube '{}'", c.name)).collect();
            let attrs = self.meta.cubes.iter().position(|c| c.kind == "attribute" && c.dims.first() == Some(&di));
            (di, name, cubes, attrs)
        });
        self.leave();
        let (_, dname, mut depends, attrs) = info?;
        if dname.starts_with("#_") {
            return Err(api_err(format!("Dimension '{dname}' is generated; it goes with what it comes from."), vec![], "Delete the attributes or the dimension it belongs to."));
        }
        if depends.is_empty() {
            if let Some(src) = self.source.as_ref() {
                let doc = document_with(src, &self.sandboxes[si].structure);
                let probe = json!({"op": "rename", "kind": "dimension", "from": dname, "to": "#_probe\u{0}"});
                if let Ok(model) = crate::compile::parse_model(&doc) {
                    for x in doc["cubes"].as_array().into_iter().flatten().filter(|x| x["deleted"] != json!(true)) {
                        let xn = x["name"].as_str().unwrap_or_default();
                        for r in x["rules"].as_array().into_iter().flatten() {
                            let t = rule_text(r);
                            if crate::compile::rename_rule(&model, &t, xn, &probe) != t {
                                depends.push(format!("rule '{}' of cube '{xn}'", rule_name(r).unwrap_or_default()));
                            }
                        }
                    }
                }
                let mut after = doc.clone();
                crate::renames::rename_document(&mut after, &probe);
                let empty = vec![];
                for (l0, l1) in doc["links"].as_array().unwrap_or(&empty).iter().zip(after["links"].as_array().unwrap_or(&empty)) {
                    if l0 != l1 {
                        depends.push(format!("link '{}'", crate::compile::py_str_pub(&l0["name"])));
                    }
                }
            }
        }
        if !depends.is_empty() {
            let n = depends.len();
            return Err(structure_err(format!("{n} thing{} dimension '{dname}', so it cannot be deleted yet.", if n == 1 { " uses" } else { "s use" }), depends,
                                     "Delete or change those first (delete_cube, save_rule), then delete it."));
        }
        let overlay = self.sandboxes[si].overlay;
        let kept = match attrs {
            Some(c) => self.input_cells(Some(overlay))?.get(c).map_or(0, |l| l.len()) + self.text.cells(Some(overlay), c).len(),
            None => 0,
        };
        let op = json!({"op": "delete_dimension", "dimension": dname});
        let mut result = self.added(si, op, "", None, None)?;
        result["note"] = json!(format!("Deleted in sandbox {sid}: it is hidden with its attribute values; reverting the commit brings it back; commit_sandbox makes it part of the model."));
        result["cells_kept"] = json!(kept);
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py _names_it: what names an element in the sandbox's document (rules, subsets, links, the default).
    fn names_it(&self, si: usize, dname: &str, el: &str, is_default: bool, is_closed: bool) -> Vec<String> {
        let Some(src) = self.source.as_ref() else { return Vec::new() };
        let doc = document_with(src, &self.sandboxes[si].structure);
        let probe = json!({"op": "rename", "kind": "element", "dimension": dname, "from": el, "to": "#_probe\u{0}"});
        let mut out = Vec::new();
        if is_default {
            out.push(format!("the default of '{dname}'"));
        }
        if is_closed {
            out.push(format!("the closed_through of '{dname}'"));
        }
        // Dec 25: the model is parsed only when some rule's text can name the element
        // (renames::may_name, as rename does; 2 s at 1M elements), and only the dimension's
        // subsets are rewritten (a rename of an element changes no link), not a copy of the whole
        // document. NIISA_CHECK_RENAME_FILTER=1 parses, rewrites every rule and compares.
        let check = crate::renames::check_rename_filter();
        let rules: Vec<(&str, &Value)> = doc["cubes"].as_array().into_iter().flatten()
            .flat_map(|c| c["rules"].as_array().into_iter().flatten().map(move |r| (c["name"].as_str().unwrap_or_default(), r))).collect();
        if check || rules.iter().any(|(_, r)| crate::renames::may_name(&rule_text(r), &probe)) {
            if let Ok(model) = crate::compile::parse_model(&doc) {
                for (cname, r) in &rules {
                    let t = rule_text(r);
                    if crate::compile::rename_rule(&model, &t, cname, &probe) != t {
                        assert!(crate::renames::may_name(&t, &probe), "NIISA_CHECK_RENAME_FILTER: rule '{}' names '{el}' but the filter passed over it", rule_name(r).unwrap_or_default());
                        out.push(format!("rule '{}' of cube '{cname}'", rule_name(r).unwrap_or_default()));
                    }
                }
            }
        }
        let dim = doc["dimensions"].as_array().and_then(|ds| ds.iter().find(|x| normalise(x["name"].as_str().unwrap_or_default()) == normalise(dname)));
        if let Some(d) = dim {
            let own = d["name"].as_str().unwrap_or_default();
            for (k, v) in d["subsets"].as_object().into_iter().flatten() {
                if crate::renames::subset(v, own, &probe) != *v {
                    out.push(format!("subset '{k}' of '{dname}'"));
                }
            }
        }
        if check {
            // The way before: the whole document renamed, its subsets and links compared.
            let mut after = doc.clone();
            crate::renames::rename_document(&mut after, &probe);
            let find = |d: &Value| d["dimensions"].as_array().and_then(|ds| ds.iter().find(|x| normalise(x["name"].as_str().unwrap_or_default()) == normalise(dname))).cloned().unwrap_or(Value::Null);
            let (d0, d1) = (find(&doc), find(&after));
            let subsets: Vec<String> = d0["subsets"].as_object().into_iter().flatten().filter(|(k, v)| d1["subsets"].get(*k) != Some(*v)).map(|(k, _)| format!("subset '{k}' of '{dname}'")).collect();
            assert!(out.iter().filter(|o| o.starts_with("subset ")).eq(subsets.iter()), "NIISA_CHECK_RENAME_FILTER: names_it's subsets differ");
            assert_eq!(doc["links"], after["links"], "NIISA_CHECK_RENAME_FILTER: renaming an element changed a link");
        }
        out
    }

    pub fn rename_object(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let kinds: Vec<String> = ["element", "dimension", "cube", "attribute"].iter().map(|k| k.to_string()).collect();
        let kind_v = args.get("kind").cloned().unwrap_or(Value::Null);
        let kind = kind_v.as_str().filter(|k| kinds.iter().any(|x| x == k)).map(String::from).ok_or_else(|| {
            api_err(format!("Cannot rename a {}.", crate::write::py_repr(&kind_v)), kinds.clone(), r#"Pass kind: "element", "dimension", "cube" or "attribute"."#)
        })?;
        let Some(mut old) = args.get("from").and_then(|v| v.as_str()).filter(|v| !v.trim().is_empty()).map(String::from) else {
            return Err(api_err("Give the name to rename (from).", vec!["from".into()], format!("Pass from, the {kind}'s name now.")));
        };
        let Some(new) = args.get("to").and_then(|v| v.as_str()).filter(|v| !v.trim().is_empty()).map(Self::joined) else {
            return Err(api_err("Give the new name (to).", vec!["to".into()], format!("Pass to, the {kind}'s new name.")));
        };
        if normalise(&new).starts_with("#_") || normalise(&old).starts_with("#_") {
            return Err(api_err("Names starting with '#_' belong to Niisa and cannot be given or renamed.", vec![],
                               "Rename the dimension or cube they come from; its #_ names follow."));
        }
        // Names as the sandbox has them (api.py _model(sandbox)).
        let meta: &crate::meta::Meta = self.sandbox_meta(si);
        let dims: Vec<String> = meta.dimensions.iter().filter(|d| !d.deleted).map(|d| d.name.clone()).collect();
        let dim_in = |name: &Value| -> Res<usize> {
            let shown = crate::compile::py_str_pub(name);
            meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(&shown) && !d.deleted).ok_or_else(|| {
                let near = closest(&shown, &dims, 5);
                api_err(format!("There is no dimension '{shown}'."), if near.is_empty() { dims.clone() } else { near },
                        "Use one of the model's dimensions; describe_model lists them.")
            })
        };
        let mut op = json!({"op": "rename", "kind": kind});
        match kind.as_str() {
            "element" | "attribute" => {
                let Some(d) = args.get("dimension").filter(|d| !d.is_null()) else {
                    return Err(api_err(format!("Renaming an {kind} needs its dimension."), dims, "Pass dimension."));
                };
                let di = dim_in(d)?;
                let dm = &meta.dimensions[di];
                let dname = dm.name.clone();
                op["dimension"] = json!(dname);
                if kind == "element" {
                    let names: Vec<String> = dm.elements.iter().map(|e| e.name.clone()).collect();
                    let Some(el) = names.iter().position(|n| normalise(n) == normalise(&old)) else {
                        let hint = if dm.find(&old).is_some() { " It is an alias; rename the element by its name." } else { "" };
                        return Err(api_err(format!("Dimension '{dname}' has no element named '{old}'.{hint}"), closest(&old, &names, 5), "Name the element as it is now."));
                    };
                    if dm.find(&new).is_some_and(|x| x as usize != el) {
                        return Err(api_err(format!("'{new}' already names an element or alias of '{dname}'."), vec![new.clone()], "Choose a name no element or alias has."));
                    }
                    old = names[el].clone();
                } else {
                    let have: Vec<String> = dm.attributes.iter().filter(|a| !dm.attr_gone(&a.0)).map(|a| a.0.clone()).collect();
                    let Some(a) = have.iter().find(|n| normalise(n) == normalise(&old)).cloned() else {
                        return Err(api_err(format!("Dimension '{dname}' has no attribute '{old}'."), have, "Name one of its attributes."));
                    };
                    if have.iter().any(|n| normalise(n) == normalise(&new) && *n != a) {
                        return Err(api_err(format!("Dimension '{dname}' already has attribute '{new}'."), have.clone(), "Choose another name."));
                    }
                    old = a;
                }
            }
            "dimension" => {
                let di = dim_in(&json!(old))?;
                let name = meta.dimensions[di].name.clone();
                if dims.iter().any(|n| normalise(n) == normalise(&new) && *n != name) {
                    return Err(api_err(format!("There is already a dimension '{new}'."), dims, "Choose another name."));
                }
                old = name;
            }
            _ => {
                let visible: Vec<String> = meta.cubes.iter().filter(|c| c.kind != "input").map(|c| c.name.clone()).collect();
                let c = meta.cubes.iter().position(|c| normalise(&c.name) == normalise(&old) && c.kind != "input")
                    .ok_or_else(|| crate::api::model_err(format!("There is no cube '{old}'."), visible, "Use one of the model's cubes."))?;
                let cm = &meta.cubes[c];
                if cm.kind != "model" && cm.kind != "link" {
                    return Err(api_err(format!("Cube '{}' is generated; rename what it comes from.", cm.name), vec![], "Rename its dimension or cube."));
                }
                let name = cm.name.clone();
                let cubes: Vec<String> = meta.cubes.iter().filter(|c| !c.deleted).map(|c| c.name.clone()).collect();
                if cubes.iter().any(|n| normalise(n) == normalise(&new) && *n != name) {
                    return Err(api_err(format!("There is already a cube '{new}'."), cubes, "Choose another name."));
                }
                old = name;
            }
        }
        if old == new {
            return Err(api_err(format!("'{old}' already has that name."), vec![old.clone()], "Give a different name."));
        }
        op["from"] = json!(old);
        op["to"] = json!(new);
        let sid = self.sandboxes[si].id.clone();
        if self.renames_as_label(si, &op) {
            if self.planning {
                return Err(deferred()); // the plan pass changes nothing; with no rebuild to plan, the call runs as it is
            }
            self.set_label(si, &mut op); // Dec 10: no number and no rule text can change: no rebuild
            let result = json!({"context": self.context(None, Some(&sid))?, "changes": [op],
                                "note": format!("Renamed in sandbox {sid}: everything that names it now uses the new name; commit_sandbox makes it part of the model.")});
            if let Some(k) = op_id {
                self.sandboxes[si].work_mut().ops.insert(k, result.clone());
            }
            return Ok(result);
        }
        // Rule texts compared only where one can name what is renamed (renames::may_name).
        let named = self.sandbox_meta(si).cubes.iter().any(|c| c.rules.iter().any(|r| crate::renames::may_name(r, &op)));
        let before = self.source.as_ref().filter(|_| named || crate::renames::check_rename_filter()).map(|src| document_with(src, &self.sandboxes[si].structure));
        let mut result = self.added(si, op, "", op_id.clone(), None)?;
        result["note"] = json!(format!("Renamed in sandbox {sid}: everything that names it now uses the new name; commit_sandbox makes it part of the model."));
        if let (Some(before), Some(src)) = (before, self.source.as_ref()) {
            let after = document_with(src, &self.sandboxes[si].structure);
            let empty = vec![];
            let (bc, ac) = (before["cubes"].as_array().unwrap_or(&empty), after["cubes"].as_array().unwrap_or(&empty));
            let mut rewritten = Vec::new();
            for (cb, ca) in bc.iter().zip(ac) {
                for (rb, ra) in cb["rules"].as_array().unwrap_or(&empty).iter().zip(ca["rules"].as_array().unwrap_or(&empty)) {
                    let (tb, ta) = (rule_text(rb), rule_text(ra));
                    if tb != ta {
                        rewritten.push(json!({"cube": ca["name"], "rule": rule_name(ra), "was": tb, "now": ta}));
                    }
                }
            }
            if !rewritten.is_empty() {
                result["rules_rewritten"] = json!(rewritten);
            }
        }
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// 8b.1 (api.py follow_renames): this model's links follow renames committed in model
    /// `source`: the relink operations in a sandbox of their own, committed as one version.
    pub fn follow_renames(&mut self, source: &str, ops: &[Value]) -> Res<Value> {
        let mut a = Map::new();
        a.insert("name".into(), json!(format!("links follow {source}")));
        let sid = self.create_sandbox(&a)?["sandbox"].as_str().unwrap_or_default().to_string();
        let si = self.sandbox_index(&sid)?;
        for op in ops {
            let mut op = op.clone();
            self.restructure(si, &mut op)?;
        }
        self.commit_sandbox(&json!(sid))
    }

    /// add_elements' checks and its operation, with the dimension's index and its element names
    /// before (batched adds: a load builds a run of them and rebuilds once).
    fn add_elements_op(&self, args: &Map<String, Value>) -> Res<(usize, Value)> {
        let arg = |k: &str| args.get(k).filter(|v| !v.is_null());
        let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
        let dim = &self.meta.dimensions[di];
        let dname = dim.name.clone();
        let elements = arg("elements");
        let lines: Option<Vec<String>> = elements.and_then(|e| e.as_array()).filter(|a| !a.is_empty())
            .and_then(|a| a.iter().map(|x| x.as_str().filter(|s| !s.trim().is_empty()).map(|s| s.trim_end().to_string())).collect());
        let Some(lines) = lines else {
            return Err(api_err(format!("elements must be a list of outline lines, not {}.", crate::write::py_repr(elements.unwrap_or(&Value::Null))),
                               vec!["elements".into()], r#"Write elements like ["Widgets", "  Blue Widgets", "-Returns"]: two spaces per level, a weight prefix where needed."#));
        };
        let (under, hierarchy, after) = (arg("under"), arg("hierarchy"), arg("after"));
        if under.is_some() && hierarchy.is_some() {
            return Err(api_err("Give under (a total to add to) or hierarchy (a new one), not both.", vec!["under".into(), "hierarchy".into()],
                               "Pass under to add below an existing total, hierarchy to add a new outline, or neither for standalone leaves."));
        }
        if after.is_some() && under.is_none() {
            return Err(api_err("after places elements among a total's children, so it needs under.", vec!["under".into()],
                               "Pass under as well, or leave after out."));
        }
        let names: Vec<String> = lines.iter().map(|l| outline_name(l)).collect();
        // 8b.2: under a leaf, which becomes a total: its inputs move to move_to or are cleared.
        let (move_to, clear) = (arg("move_to"), arg("clear"));
        if (move_to.is_some() || clear.is_some()) && under.is_none() {
            return Err(api_err("move_to and clear go with under: a leaf that becomes a total.", vec!["under".into()],
                               "Pass under (the leaf), with move_to (a new child for its inputs) or clear: true."));
        }
        if let Some(c) = clear.filter(|c| !c.is_boolean()) {
            return Err(api_err(format!("clear must be true or false, not {}.", crate::write::py_repr(c)), vec!["clear".into()],
                               "Pass clear: true to clear the leaf's inputs."));
        }
        let clear = clear.and_then(|c| c.as_bool()).unwrap_or(false);
        if move_to.is_some() && clear {
            return Err(api_err("Give move_to or clear, not both.", vec!["move_to".into(), "clear".into()],
                               "Move the leaf's inputs to a new child, or clear them."));
        }
        let mut move_name = Value::Null;
        if let Some(m) = move_to {
            let given = crate::compile::py_str_pub(m);
            let kids: Vec<String> = lines.iter().filter(|l| outline_depth(l) == 0).map(|l| outline_name(l)).collect();
            let hit = kids.iter().find(|k| normalise(k) == normalise(&given)).cloned();
            let has_children = |name: &str| lines.windows(2).any(|w| outline_name(&w[0]) == name && outline_depth(&w[1]) > 0);
            let Some(hit) = hit.filter(|h| !has_children(h)) else {
                let uname = under.map(|u| crate::compile::py_str_pub(u)).unwrap_or_default();
                return Err(api_err(format!("move_to names '{given}', which is not one of the new leaves directly under '{uname}'."), kids,
                                   "Name one of the new children (a leaf) to hold the inputs."));
            };
            move_name = json!(hit);
        }
        let mut under_name = Value::Null;
        let mut hierarchy_name = Value::Null;
        let mut after_name = Value::Null;
        if let Some(u) = under {
            let total = Self::resolve(dim, &crate::compile::py_str_pub(u))?;
            let uname = dim.elements[total as usize].name.clone();
            if (!move_name.is_null() || clear) && !dim.elements[total as usize].children.is_empty() {
                return Err(api_err(format!("'{uname}' is a total already; move_to and clear are for a leaf that becomes one."), vec!["under".into()],
                                   "Leave move_to and clear out when adding to a total."));
            }
            if outline_depth(&lines[0]) != 0 {
                let first = lines[0].trim().to_string();
                return Err(api_err(format!("The first line '{first}' is indented; lines are relative to '{uname}', so its children start at no indent."),
                                   vec![first], "Indent the total's children by nothing and their own children by two spaces."));
            }
            if let Some(a) = after {
                let kids: Vec<String> = dim.elements[total as usize].children.iter().map(|(c, _)| dim.elements[*c as usize].name.clone()).collect();
                let given = crate::compile::py_str_pub(a);
                let Some(hit) = kids.iter().find(|k| normalise(k) == normalise(&given)) else {
                    return Err(api_err(format!("'{given}' is not a child of '{uname}' in '{dname}'."),
                                       if kids.is_empty() { vec!["(no children)".into()] } else { kids.clone() },
                                       format!("Name one of the children of '{uname}', or leave after out to add at the end.")));
                };
                after_name = json!(hit);
            }
            under_name = json!(uname);
        } else if let Some(h) = hierarchy {
            let h = Self::joined(&crate::compile::py_str_pub(h));
            if dim.hierarchies.iter().any(|(x, _)| normalise(x) == normalise(&h)) {
                return Err(api_err(format!("Dimension '{dname}' already has hierarchy '{h}'."), dim.hierarchies.iter().map(|x| x.0.clone()).collect(),
                                   "Add to it with under (one of its totals), or name a new hierarchy."));
            }
            hierarchy_name = json!(h);
        } else {
            for l in &lines {
                if outline_depth(l) != 0 || outline_name(l) != l.trim() {
                    return Err(api_err("Without under or hierarchy, elements are standalone leaves: give plain names, not an outline.",
                                       vec!["under".into(), "hierarchy".into()], "Pass under to add below a total, or hierarchy to add an outline."));
                }
            }
            for n in &names {
                if dim.find_name(&normalise(n)).is_some() {
                    return Err(api_err(format!("Element '{n}' already exists in '{dname}'."), vec![n.clone()], "Leave it out; add only new elements."));
                }
            }
        }
        let mut metadata = Value::Null;
        if let Some(m) = arg("metadata") {
            let Some(obj) = m.as_object().filter(|o| o.values().all(|v| v.is_object())) else {
                return Err(api_err(format!("metadata must be an object of element name to metadata, not {}.", crate::write::py_repr(m)), vec!["metadata".into()],
                                   r#"Write metadata like {"Headcount": {"type": "fixed(1)", "unit": "FTE"}}."#));
            };
            for n in obj.keys() {
                if !names.iter().any(|x| normalise(x) == normalise(n)) {
                    return Err(api_err(format!("metadata names '{n}', which these lines do not list."), names.clone(),
                                       "Give metadata only for elements in the lines; set_metadata changes existing ones."));
                }
            }
            metadata = m.clone();
        }
        let mut op = json!({"op": "add_elements", "dimension": dname, "under": under_name, "hierarchy": hierarchy_name, "elements": lines,
                            "metadata": metadata, "after": after_name});
        if !move_name.is_null() {
            op["move_to"] = move_name;
        }
        if clear {
            op["clear"] = json!(true);
        }
        Ok((di, op))
    }

    /// api.py _add_many: a load's adds (one step per existing parent, a hierarchy per new top) in
    /// one rebuild. Each is checked as add_elements checks it, against the dimension as the load
    /// found it: the plan only adds under elements that were there before the load.
    pub(crate) fn add_many(&mut self, sid: &str, steps: &[Map<String, Value>]) -> Res<()> {
        let si = self.sandboxes.iter().position(|s| s.id == sid).ok_or_else(|| internal_err("no sandbox"))?;
        self.enter(sid);
        let ops: Res<Vec<Value>> = steps.iter().map(|a| self.add_elements_op(a).map(|(_, op)| op)).collect();
        self.leave();
        let mut all: Vec<Value> = self.sandboxes[si].structure.iter().map(without_was).collect();
        all.extend(ops?);
        self.restructure_ops(si, all, false)?;
        Ok(())
    }

    pub fn add_elements(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let (di, mut op) = self.add_elements_op(args)?;
        let sid = self.sandboxes[si].id.clone();
        // the sandbox's elements before (api.py: its dimension), and the rule-area report's leaf
        // under which elements go, which becomes a total (new elements cover nothing before)
        // Dec 25 (1M-element adds): where the new dimension's first ids hold exactly the names
        // the elements before had (the ledger keeps them, as a rule) and no element after them is
        // deleted, only those after can be new; one of them is not when a deleted element among
        // the first holds its name (two live elements never share one). Otherwise, and with
        // NIISA_FULL_NAMES=1, every name is compared, as before (1M names hashed twice);
        // NIISA_CHECK_NAMES=1 does both and compares.
        let (full, check) = (std::env::var("NIISA_FULL_NAMES").is_ok_and(|v| v == "1"), std::env::var("NIISA_CHECK_NAMES").is_ok_and(|v| v == "1"));
        let (names_before, dname, grown) = {
            let meta = self.sandbox_meta(si);
            let dm = &meta.dimensions[di];
            let names: Vec<String> = dm.elements.iter().map(|e| e.name.clone()).collect();
            let under = op.get("under").and_then(|u| u.as_str()).and_then(|u| dm.find(u)).filter(|&u| dm.is_leaf(u));
            (names, dm.name.clone(), under.map(|u| dm.elements[u as usize].name.clone()))
        };
        let areas_before = match &grown {
            Some(u) => self.rule_areas(si, &dname, std::slice::from_ref(u)),
            None => Vec::new(),
        };
        self.restructure(si, &mut op)?;
        let side = self.sandboxes[si].side.expect("additions give a sandbox its own model");
        let nd = &self.sides[&side].meta.dimensions[di];
        let had = names_before.len();
        let by_name = || -> Vec<String> {
            let before: HashSet<String> = names_before.iter().map(|n| normalise(n)).collect();
            nd.elements.iter().filter(|e| !before.contains(&normalise(&e.name))).map(|e| e.name.clone()).collect()
        };
        let quick = !full && nd.elements.len() >= had && nd.elements.iter().zip(&names_before).all(|(e, n)| e.name == *n)
            && nd.elements[had..].iter().all(|e| !e.deleted);
        let added: Vec<String> = if quick {
            nd.elements[had..].iter().filter(|e| !nd.deleted_elements.get(&normalise(&e.name)).is_some_and(|&k| (k as usize) < had))
                .map(|e| e.name.clone()).collect()
        } else {
            by_name()
        };
        if quick && check {
            assert_eq!(added, by_name(), "NIISA_CHECK_NAMES: the elements added differ from those found by name");
        }
        let mut result = json!({"context": self.context(None, Some(&sid))?, "changes": [op],
                            "note": format!("Added in sandbox {sid}: reads and writes in this sandbox see them; new elements list last in definition order. commit_sandbox makes it part of the model."),
                            "added": added.clone()});
        if let Some(u) = grown {
            let names: Vec<String> = std::iter::once(u).chain(added).collect();
            self.report_areas(si, &mut result, &dname, &names, &areas_before);
        }
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    pub fn undo_structure(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let (si, op_id, replayed) = self.structure_sandbox(args)?;
        if let Some(r) = replayed {
            return Ok(r);
        }
        let sid = self.sandboxes[si].id.clone();
        let n = self.sandboxes[si].structure.len();
        if n == 0 {
            return Err(api_err(format!("Sandbox '{sid}' has no structure changes to undo."), vec![], "diff_sandbox lists a sandbox's structure changes."));
        }
        let steps = match args.get("steps") {
            None => Some(1),
            Some(v) => v.as_i64().filter(|s| *s >= 1 && *s as usize <= n && !v.is_boolean() && (v.is_i64() || v.is_u64())),
        };
        let Some(steps) = steps.map(|s| s as usize) else {
            return Err(api_err(format!("steps must be 1 to {n}, the sandbox's structure changes, not {}.", crate::write::py_repr(args.get("steps").unwrap())),
                               (1..=n).map(|i| i.to_string()).collect(), "Pass how many of the latest structure changes to take back."));
        };
        // Names of every written cell as the sandbox sees them now, for the writes the undo drops.
        let names: std::collections::HashMap<crate::api::CellKey, Value> =
            self.sandboxes[si].work().writes.iter().map(|(k, _)| (k.clone(), self.names(k.0, &k.1))).collect();
        // by cube number, every cube (cube_names() leaves deleted ones out, so its positions are not numbers)
        let cube_names: Vec<String> = self.meta.cubes.iter().map(|c| c.name.clone()).collect();
        let undone: Vec<Value> = self.sandboxes[si].structure[n - steps..].to_vec();
        let keep: Vec<Value> = self.sandboxes[si].structure[..n - steps].iter().map(without_was).collect();
        let own = self.needs_model(&self.sandboxes[si].structure);
        let dropped = self.restructure_ops(si, keep, own)?;
        let mut note = format!("Took back {steps} structure change{} in sandbox {sid}.", if steps == 1 { "" } else { "s" });
        let mut result = json!({"context": self.context(None, Some(&sid))?, "undone": undone, "structure_changes": self.sandboxes[si].structure.len(),
                                "note": ""});
        if !dropped.is_empty() {
            let k = dropped.len();
            result["writes_dropped"] = Value::Array(dropped.iter().take(crate::api::MAX_ROWS as usize)
                .map(|key| json!({"cube": cube_names[key.0], "cell": names[key]})).collect());
            note += &format!(" {k} write{} to elements or cubes those changes added {} dropped.", if k == 1 { "" } else { "s" }, if k == 1 { "was" } else { "were" });
        }
        result["note"] = json!(note);
        if let Some(k) = op_id {
            self.sandboxes[si].work_mut().ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// Commit through the rebuild path: `engine` (built from the sandbox's inputs under its model)
    /// and its Side's meta become the base's. The subset pools stay the base's (commit applies the
    /// sandbox's subset operations to them), as in the reference. Open sandboxes still on the old
    /// engine keep it, and its meta, as a Side.
    /// `engine`: None to take the Side's own engine (its overlay folded in, 8a.5).
    pub(crate) fn swap_base(&mut self, engine: Option<crate::engine::Engine<K>>, side: u32) {
        let s = self.sides.remove(&side).expect("the sandbox's side");
        let mut engine = engine.unwrap_or(s.engine);
        let mut meta = s.meta;
        let rule_subsets = meta.dimensions.iter()
            .flat_map(|d| d.subsets.iter().filter(|x| x.in_rules).map(move |x| (d.name.clone(), normalise(&x.name))))
            .collect();
        for (d, old) in meta.dimensions.iter_mut().zip(&self.meta.dimensions) {
            d.subsets = old.subsets.clone();
        }
        engine.continue_overlay_ids(&self.engine);
        engine.model.reshapes = self.engine.model.reshapes.clone(); // Dec 6: the base's committed reshapes carry on
        let old_engine = std::mem::replace(&mut self.engine, engine);
        let old_meta = std::mem::replace(&mut self.meta, meta);
        self.rule_subsets = rule_subsets;
        if self.sandboxes.iter().any(|x| x.side.is_none()) {
            let id = self.next_side;
            self.next_side += 1;
            self.sides.insert(id, crate::api::Side { engine: old_engine, meta: old_meta, doc: None, export: None });
            for x in self.sandboxes.iter_mut().filter(|x| x.side.is_none()) {
                x.side = Some(id);
            }
        }
        self.drop_unused_sides();
        self.refresh_all_aliases();
    }

    /// The dimensions as a sandbox sees them (its Side's meta, or the base's).
    fn side_dims(&self, si: usize) -> &[crate::meta::DimMeta] {
        &self.sandbox_meta(si).dimensions
    }
}

// ----- a whole document as operations (8a.4b, structure.py document_ops) -------------------------

/// structure.py without_null_labels: null descriptions, units and settings left out, as if not
/// given (the compiler would read null as the text 'None').
pub(crate) fn without_null_labels(doc: &Value) -> Value {
    fn drop(holder: &mut Value, keys: &[&str]) {
        if let Some(o) = holder.as_object_mut() {
            for k in keys {
                if o.get(*k).is_some_and(|v| v.is_null()) {
                    o.shift_remove(*k);
                }
            }
        }
    }
    let mut out = doc.clone();
    drop(&mut out, &["description", "settings"]);
    if let Some(dims) = out.get_mut("dimensions").and_then(|d| d.as_array_mut()) {
        for d in dims {
            drop(d, &["description"]);
            if let Some(els) = d.get_mut("elements").and_then(|e| e.as_object_mut()) {
                for meta in els.values_mut() {
                    drop(meta, &["description", "unit"]);
                }
            }
        }
    }
    if let Some(cubes) = out.get_mut("cubes").and_then(|c| c.as_array_mut()) {
        for c in cubes {
            drop(c, &["description"]);
        }
    }
    out
}

/// A document list of named objects, by normalised name (the first of each name), in order.
fn named_items(items: &Value) -> Vec<(String, &Value)> {
    let mut out: Vec<(String, &Value)> = Vec::new();
    for item in items.as_array().into_iter().flatten() {
        if let Some(n) = item.as_object().and_then(|o| o.get("name")).and_then(|n| n.as_str()) {
            let key = normalise(n);
            if !out.iter().any(|(k, _)| *k == key) {
                out.push((key, item));
            }
        }
    }
    out
}

fn find_named<'a>(items: &[(String, &'a Value)], key: &str) -> Option<&'a Value> {
    items.iter().find(|(k, _)| k == key).map(|(_, v)| *v)
}

/// Python truthiness of a JSON value.
fn falsy(v: &Value) -> bool {
    match v {
        Value::Null => true,
        Value::Bool(b) => !b,
        Value::Number(n) => n.as_f64() == Some(0.0),
        Value::String(s) => s.is_empty(),
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
    }
}

/// An element's metadata in a document dimension, read only (an empty object when it has none).
fn doc_meta(dim: &Value, name: &str) -> Value {
    let Some(elements) = dim.get("elements").and_then(|e| e.as_object()) else { return json!({}) };
    match elements.iter().find(|(k, _)| normalise(k) == normalise(name)) {
        Some((_, m)) if m.is_object() => m.clone(),
        _ => json!({}),
    }
}

fn weight_prefix(w: &Value) -> String {
    match w.as_i64() {
        Some(1) => String::new(),
        Some(-1) => "-".into(),
        Some(0) => "~".into(),
        _ => format!("*{} ", crate::compile::py_str_pub(w)),
    }
}

fn join_ws(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// save_rule and delete_rule operations that turn rule list `have` into `want`: deletes first,
/// then from the last rule back, each one put before the rule after it.
fn rule_ops(cube: &str, have: &[Value], want: &[Value]) -> Vec<Value> {
    if have == want {
        return vec![];
    }
    let names: Vec<Option<String>> = want.iter().map(rule_name).collect();
    let distinct: std::collections::HashSet<String> = names.iter().flatten().map(|n| normalise(n)).collect();
    if names.iter().any(|n| n.is_none()) || have.iter().any(|r| rule_name(r).is_none()) || distinct.len() != names.len() {
        return vec![]; // not expressible as named rule changes: the check after refuses
    }
    let names: Vec<String> = names.into_iter().map(|n| n.unwrap()).collect();
    let mut doc = json!({"cubes": [{"name": cube, "rules": have}]});
    let mut ops = Vec::new();
    let listed: Vec<Value> = have.to_vec();
    for r in &listed {
        let n = rule_name(r).unwrap();
        if !distinct.contains(&normalise(&n)) {
            let op = json!({"op": "delete_rule", "cube": cube, "rule": n});
            apply_to_document(&mut doc, &op);
            ops.push(op);
        }
    }
    for i in (0..want.len()).rev() {
        let name = &names[i];
        let after = names.get(i + 1);
        let rules = doc["cubes"][0]["rules"].as_array().unwrap();
        let at = rule_at(rules, name);
        if let Some(a) = at {
            let next_ok = match after {
                None => true,
                Some(af) => a + 1 < rules.len() && normalise(&rule_name(&rules[a + 1]).unwrap_or_default()) == normalise(af),
            };
            if rules[a] == want[i] && next_ok {
                continue;
            }
        }
        let rule = at.map_or(name.clone(), |a| rule_name(&rules[a]).unwrap_or_default());
        let op = json!({"op": "save_rule", "cube": cube, "rule": rule, "definition": want[i], "before": after});
        apply_to_document(&mut doc, &op);
        ops.push(op);
    }
    ops
}

struct DimOps<'a> {
    name: String,
    want: &'a Value,
    els: &'a [Value],
    existing: std::collections::HashSet<String>,
    placed: std::collections::HashSet<String>,
    ops: Vec<Value>,
}

impl DimOps<'_> {
    fn subtree(&self, i: usize, depth: usize, w: &Value, seen: &mut Vec<usize>) -> Vec<String> {
        let mut out = vec![format!("{}{}{}", "  ".repeat(depth), weight_prefix(w), self.els[i]["name"].as_str().unwrap_or_default())];
        for cw in self.els[i]["children"].as_array().into_iter().flatten() {
            let c = cw[0].as_u64().unwrap_or_default() as usize;
            if !seen.contains(&c) {
                seen.push(c);
                out.extend(self.subtree(c, depth + 1, &cw[1], seen));
                seen.pop();
            }
        }
        out
    }

    fn adding(&mut self, lines: Vec<String>, under: Value, hierarchy: Value, after: Value) {
        let mut meta = Map::new();
        for line in &lines {
            let n = outline_name(line);
            let key = normalise(&n);
            if self.existing.contains(&key) || self.placed.contains(&key) {
                continue;
            }
            self.placed.insert(key.clone());
            let m = doc_meta(self.want, &n);
            if !falsy(&m) {
                let k = self.want["elements"].as_object().and_then(|e| e.keys().find(|k| normalise(k) == key)).cloned().unwrap_or(n);
                meta.insert(k, m);
            }
        }
        let metadata = if meta.is_empty() { Value::Null } else { Value::Object(meta) };
        self.ops.push(json!({"op": "add_elements", "dimension": self.name, "under": under, "hierarchy": hierarchy,
                             "elements": lines, "metadata": metadata, "after": after}));
    }
}

/// Operations that turn document dimension `have` into `want`, as far as additions can; `cur`
/// and `tgt` are their compiled exports (export_api).
fn dimension_ops(have: &Value, want: &Value, cur: &Value, tgt: &Value) -> Vec<Value> {
    let name = cur["name"].as_str().unwrap_or_default().to_string();
    let mut ops = Vec::new();
    if want["description"] != have["description"] {
        ops.push(json!({"op": "set_metadata", "target": {"dimension": name}, "set": {"description": want["description"]}}));
    }
    if let Some(wanted) = want["attributes"].as_object() {
        let known: std::collections::HashSet<String> = have["attributes"].as_object().into_iter().flatten().map(|(k, _)| normalise(k)).collect();
        for (k, v) in wanted {
            if !known.contains(&normalise(k)) {
                ops.push(json!({"op": "add_attribute", "dimension": name, "attribute": join_ws(k), "definition": v}));
            }
        }
    }
    let empty = vec![];
    let cur_els = cur["elements"].as_array().unwrap_or(&empty);
    let els = tgt["elements"].as_array().unwrap_or(&empty);
    let existing: std::collections::HashSet<String> = cur_els.iter().map(|e| normalise(e["name"].as_str().unwrap_or_default())).collect();
    let at: std::collections::HashMap<String, usize> = els.iter().enumerate().map(|(i, e)| (normalise(e["name"].as_str().unwrap_or_default()), i)).collect();
    let new: Vec<bool> = els.iter().map(|e| !existing.contains(&normalise(e["name"].as_str().unwrap_or_default()))).collect();
    let mut d = DimOps { name: name.clone(), want, els, existing, placed: Default::default(), ops };
    for e in cur_els {
        let Some(&ti) = at.get(&normalise(e["name"].as_str().unwrap_or_default())) else { continue };
        let te = &els[ti];
        let mut groups: Vec<(Value, Vec<String>)> = Vec::new();
        let mut run: Vec<String> = Vec::new();
        let mut prev = Value::Null;
        for cw in te["children"].as_array().into_iter().flatten() {
            let c = cw[0].as_u64().unwrap_or_default() as usize;
            if new[c] {
                run.extend(d.subtree(c, 0, &cw[1], &mut vec![c]));
            } else {
                if !run.is_empty() {
                    groups.push((prev.clone(), std::mem::take(&mut run)));
                }
                prev = els[c]["name"].clone();
            }
        }
        if !run.is_empty() {
            groups.push((Value::Null, run));
        }
        for (after, lines) in groups {
            d.adding(lines, te["name"].clone(), Value::Null, after);
        }
    }
    let have_h: std::collections::HashSet<String> =
        cur["hierarchies"].as_array().into_iter().flatten().map(|h| normalise(h[0].as_str().unwrap_or_default())).collect();
    let outlines = want["hierarchies"].as_object();
    for hr in tgt["hierarchies"].as_array().into_iter().flatten() {
        let h = hr[0].as_str().unwrap_or_default();
        if have_h.contains(&normalise(h)) {
            continue;
        }
        let given = outlines.and_then(|o| o.iter().find(|(k, _)| normalise(k) == normalise(h))).map(|(_, v)| v);
        let lines: Vec<String> = match given.and_then(|v| v.as_array()).filter(|a| a.iter().all(|x| x.is_string())) {
            Some(a) => a.iter().map(|x| x.as_str().unwrap().to_string()).collect(),
            None => {
                let root = hr[1].as_u64().unwrap_or_default() as usize;
                d.subtree(root, 0, &json!(1), &mut vec![root])
            }
        };
        let lines = lines.into_iter().filter(|x| !is_blank(x)).map(|x| x.trim_end().to_string()).collect();
        d.adding(lines, Value::Null, json!(h), Value::Null);
    }
    let alone: Vec<String> = els.iter().enumerate()
        .filter(|(i, e)| new[*i] && !d.placed.contains(&normalise(e["name"].as_str().unwrap_or_default()))
                && falsy(&e["children"]) && falsy(&e["parents"]))
        .map(|(_, e)| e["name"].as_str().unwrap_or_default().to_string()).collect();
    if !alone.is_empty() {
        d.adding(alone, Value::Null, Value::Null, Value::Null);
    }
    let mut ops = d.ops;
    // labels of existing elements: description, unit and format set, aliases only added
    for e in cur_els {
        let en = e["name"].as_str().unwrap_or_default();
        let (old, now) = (doc_meta(have, en), doc_meta(want, en));
        let mut change = Map::new();
        for k in ["description", "unit", "format"] {
            if now[k] != old[k] {
                change.insert(k.into(), now[k].clone());
            }
        }
        if now["aliases"] != old["aliases"] {
            let was = if falsy(&old["aliases"]) { json!([]) } else { old["aliases"].clone() };
            let aliases = if falsy(&now["aliases"]) { json!([]) } else { now["aliases"].clone() };
            if let Some(list) = aliases.as_array().filter(|a| a.iter().all(|x| x.is_string())) {
                let theirs: std::collections::HashSet<String> = list.iter().map(|a| normalise(a.as_str().unwrap())).collect();
                if was.as_array().into_iter().flatten().filter_map(|a| a.as_str()).all(|a| theirs.contains(&normalise(a))) {
                    change.insert("aliases".into(), aliases.clone());
                }
            }
        }
        if !change.is_empty() {
            ops.push(json!({"op": "set_metadata", "target": {"dimension": name, "element": en}, "set": change}));
        }
    }
    // subsets: deleted, then saved (a new one goes last, a replaced one keeps its place)
    let none = Map::new();
    let subsets = have["subsets"].as_object().unwrap_or(&none);
    let wanted = want["subsets"].as_object().unwrap_or(&none);
    for k in subsets.keys() {
        if !wanted.keys().any(|w| normalise(w) == normalise(k)) {
            ops.push(json!({"op": "delete_subset", "dimension": name, "subset": k}));
        }
    }
    for (k, v) in wanted {
        let same = subsets.keys().find(|s| normalise(s) == normalise(k));
        let joined = join_ws(k);
        if same.is_none_or(|s| subsets[s] != *v || *s != joined) {
            ops.push(json!({"op": "save_subset", "dimension": name, "subset": joined, "definition": v}));
        }
    }
    ops
}

/// The structure operations that turn model document `have` into `want`, as far as additions
/// and label changes can: `cur` and `tgt` are their compiled exports (export_api).
/// structure.py _grant_ops (security step 1a): the grants a dimension gains, changes and loses.
fn grant_ops(dim: &Value, have: &Value, want: &Value) -> Vec<Value> {
    fn keyed(grants: &Value) -> Vec<((String, &'static str, String), &Value)> {
        let mut out: Vec<((String, &'static str, String), &Value)> = Vec::new();
        for g in grants.as_array().into_iter().flatten() {
            let (Some(role), true) = (g.get("role").and_then(Value::as_str), !(g.get("element").is_some() && g.get("subset").is_some())) else { continue };
            let (kind, name) = grant_target(g);
            let key = (normalise(role), kind, name);
            if !out.iter().any(|(k, _)| *k == key) {
                out.push((key, g));
            }
        }
        out
    }
    let (old, new) = (keyed(have), keyed(want));
    let mut ops = Vec::new();
    for (k, g) in &old {
        if !new.iter().any(|(n, _)| n == k) {
            let mut m = Map::new();
            for (f, v) in [("op", json!("delete_grant")), ("dimension", dim.clone()), ("role", g["role"].clone())] {
                m.insert(f.into(), v);
            }
            put_grant_on(&mut m, g);
            ops.push(Value::Object(m));
        }
    }
    for (k, g) in &new {
        if old.iter().find(|(o, _)| o == k).is_none_or(|(_, o)| o.get("right") != g.get("right")) {
            let mut m = Map::new();
            for (f, v) in [("op", json!("save_grant")), ("dimension", dim.clone()), ("role", json!(join_ws(g["role"].as_str().unwrap_or_default())))] {
                m.insert(f.into(), v);
            }
            put_grant_on(&mut m, g);
            m.insert("right".into(), g.get("right").cloned().unwrap_or(Value::Null));
            ops.push(Value::Object(m));
        }
    }
    ops
}

pub(crate) fn document_ops(have: &Value, want: &Value, cur: &Value, tgt: &Value) -> Vec<Value> {
    let mut ops = Vec::new();
    let mut change = Map::new();
    for k in ["description", "settings"] {
        if want[k] != have[k] {
            change.insert(k.into(), want[k].clone());
        }
    }
    if !change.is_empty() {
        ops.push(json!({"op": "set_metadata", "target": {}, "set": change}));
    }
    let (dims, cur_dims, tgt_dims) = (named_items(&have["dimensions"]), named_items(&cur["dimensions"]), named_items(&tgt["dimensions"]));
    for (key, d) in named_items(&want["dimensions"]) {
        match find_named(&dims, &key) {
            None => ops.push(json!({"op": "add_dimension", "dimension": join_ws(d["name"].as_str().unwrap()), "definition": d})),
            Some(h) => {
                if let (Some(c), Some(t)) = (find_named(&cur_dims, &key), find_named(&tgt_dims, &key)) {
                    ops.extend(dimension_ops(h, d, c, t));
                    ops.extend(grant_ops(&c["name"], &h["grants"], &d["grants"]));
                }
            }
        }
    }
    let (cubes, cur_cubes) = (named_items(&have["cubes"]), named_items(&cur["cubes"]));
    for (key, c) in named_items(&want["cubes"]) {
        let Some(h) = find_named(&cubes, &key) else {
            ops.push(json!({"op": "add_cube", "cube": join_ws(c["name"].as_str().unwrap()), "definition": c}));
            continue;
        };
        let name = find_named(&cur_cubes, &key).unwrap_or(h)["name"].clone();
        if c["description"] != h["description"] {
            ops.push(json!({"op": "set_metadata", "target": {"cube": name}, "set": {"description": c["description"]}}));
        }
        if c["default_format"] != h["default_format"] {
            ops.push(json!({"op": "set_metadata", "target": {"cube": name}, "set": {"default_format": c["default_format"]}}));
        }
        let or_empty = |v: &Value| if falsy(v) { json!([]) } else { v.clone() };
        let (hr, wr) = (or_empty(&h["rules"]), or_empty(&c["rules"]));
        if let (Some(hr), Some(wr)) = (hr.as_array(), wr.as_array()) {
            ops.extend(rule_ops(name.as_str().unwrap_or_default(), hr, wr));
        }
    }
    ops.extend(rights_ops(&have["rights"], &want["rights"]));
    ops
}

/// structure.py _rights_ops: the rights rules a document gains, changes and loses.
fn rights_ops(have: &Value, want: &Value) -> Vec<Value> {
    let keyed = |v: &Value| -> Vec<((String, String, Vec<(String, String)>), Value)> {
        let mut out: Vec<((String, String, Vec<(String, String)>), Value)> = Vec::new();
        for r in v.as_array().into_iter().flatten() {
            if r.is_object() && r["role"].is_string() && r["cube"].is_string() {
                let k = rights_key(r);
                if !out.iter().any(|x| x.0 == k) {
                    out.push((k, r.clone()));
                }
            }
        }
        out
    };
    let (old, new) = (keyed(have), keyed(want));
    let mut ops = Vec::new();
    let with_slice = |m: &mut Map<String, Value>, r: &Value| {
        if r["slice"].as_object().is_some_and(|x| !x.is_empty()) {
            m.insert("slice".into(), r["slice"].clone());
        }
    };
    for (k, r) in &old {
        if !new.iter().any(|x| &x.0 == k) {
            let mut m = Map::new();
            m.insert("op".into(), json!("delete_rights"));
            m.insert("role".into(), r["role"].clone());
            m.insert("cube".into(), r["cube"].clone());
            with_slice(&mut m, r);
            ops.push(Value::Object(m));
        }
    }
    for (k, r) in &new {
        if old.iter().find(|x| &x.0 == k).is_none_or(|x| &x.1 != r) {
            let mut m = Map::new();
            m.insert("op".into(), json!("save_rights"));
            m.insert("role".into(), json!(join_ws(r["role"].as_str().unwrap_or_default())));
            m.insert("cube".into(), r["cube"].clone());
            with_slice(&mut m, r);
            m.insert("rule".into(), r.get("rule").cloned().unwrap_or(Value::Null));
            if r["deciders"].as_array().is_some_and(|x| !x.is_empty()) {
                m.insert("deciders".into(), r["deciders"].clone());
            }
            ops.push(Value::Object(m));
        }
    }
    ops
}

/// structure.py _named_dimension: an export_api dimension with element ids as names.
fn named_dimension(d: &Value) -> (Map<String, Value>, Vec<(String, Value)>, Vec<(String, Value)>) {
    let names: Vec<Value> = d["elements"].as_array().into_iter().flatten().map(|e| e["name"].clone()).collect();
    let id = |v: &Value| names[v.as_u64().unwrap_or_default() as usize].clone();
    let mut out: Map<String, Value> = d.as_object().unwrap().iter().filter(|(k, _)| *k != "elements" && *k != "subsets")
        .map(|(k, v)| (k.clone(), v.clone())).collect();
    out.insert("hierarchies".into(), Value::Array(d["hierarchies"].as_array().into_iter().flatten().map(|h| json!([h[0], id(&h[1])])).collect()));
    out.insert("default".into(), if d["default"].is_null() { Value::Null } else { id(&d["default"]) });
    let elements = d["elements"].as_array().into_iter().flatten().map(|e| {
        let mut x = e.clone();
        for k in ["children", "parents"] {
            x[k] = Value::Array(e[k].as_array().into_iter().flatten().map(|cw| json!([id(&cw[0]), cw[1]])).collect());
        }
        (normalise(e["name"].as_str().unwrap_or_default()), x)
    }).collect();
    let subsets = d["subsets"].as_array().into_iter().flatten().filter(|s| s["standard"] != json!(true)).map(|s| {
        let mut x = Map::new();
        for k in ["name", "description", "scope", "owner", "spec"] {
            x.insert(k.into(), s[k].clone());
        }
        (normalise(s["name"].as_str().unwrap_or_default()), Value::Object(x))
    }).collect();
    (out, elements, subsets)
}

fn lookup<'a>(items: &'a [(String, Value)], key: &str) -> Option<&'a Value> {
    items.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

/// Whether the names both lists hold come in another order.
fn order_differs(have: &[String], want: &[String]) -> bool {
    let a: Vec<&String> = have.iter().filter(|n| want.contains(n)).collect();
    let b: Vec<&String> = want.iter().filter(|n| have.contains(n)).collect();
    a != b
}

/// Each pair of named items in `want` order, then those only `have` lists: (key, want, have).
fn paired<'a>(want: &'a [(String, Value)], have: &'a [(String, Value)]) -> Vec<(&'a String, Option<&'a Value>, Option<&'a Value>)> {
    let mut out: Vec<_> = want.iter().map(|(k, v)| (k, Some(v), lookup(have, k))).collect();
    out.extend(have.iter().filter(|(k, _)| lookup(want, k).is_none()).map(|(k, v)| (k, None, Some(v))));
    out
}

/// structure.py export_differences: what differs between two compiled models, each given as
/// (export_api, export_model), named for an agent. Empty when they are equal.
pub(crate) fn export_differences(have: (&Value, &Value), want: (&Value, &Value)) -> Vec<String> {
    if have == want {
        return vec![];
    }
    let mut out: Vec<String> = Vec::new();
    fn note(out: &mut Vec<String>, label: String) {
        if !out.contains(&label) {
            out.push(label);
        }
    }
    let ((ha, hm), (wa, wm)) = (have, want);
    for k in ["name", "description", "settings"] {
        if ha[k] != wa[k] {
            note(&mut out, format!("the model's {k}"));
        }
    }
    let dim_list = |a: &Value| -> Vec<(String, (Map<String, Value>, Vec<(String, Value)>, Vec<(String, Value)>))> {
        a["dimensions"].as_array().into_iter().flatten().map(|d| (normalise(d["name"].as_str().unwrap_or_default()), named_dimension(d))).collect()
    };
    let (hd, wd) = (dim_list(ha), dim_list(wa));
    for (key, (d, de, ds)) in &wd {
        let dname = d["name"].as_str().unwrap_or_default();
        let Some((_, (h, he, hs))) = hd.iter().find(|(k, _)| k == key) else {
            note(&mut out, format!("dimension '{dname}'"));
            continue;
        };
        let keys: Vec<&String> = d.keys().chain(h.keys().filter(|k| !d.contains_key(*k))).collect();
        for k in keys {
            if d.get(k).unwrap_or(&Value::Null) != h.get(k).unwrap_or(&Value::Null) {
                note(&mut out, format!("dimension '{dname}': {k}"));
            }
        }
        for (_, w, hv) in paired(de, he) {
            if w != hv {
                note(&mut out, format!("element '{}' of '{dname}'", w.or(hv).unwrap()["name"].as_str().unwrap_or_default()));
            }
        }
        let keys = |l: &[(String, Value)]| l.iter().map(|(k, _)| k.clone()).collect::<Vec<_>>();
        if order_differs(&keys(he), &keys(de)) {
            note(&mut out, format!("dimension '{dname}': element order"));
        }
        for (_, w, hv) in paired(ds, hs) {
            if w != hv {
                note(&mut out, format!("subset '{}' of '{dname}'", w.or(hv).unwrap()["name"].as_str().unwrap_or_default()));
            }
        }
        if order_differs(&keys(hs), &keys(ds)) {
            note(&mut out, format!("dimension '{dname}': subset order"));
        }
    }
    for (key, (h, _, _)) in &hd {
        if !wd.iter().any(|(k, _)| k == key) {
            note(&mut out, format!("dimension '{}'", h["name"].as_str().unwrap_or_default()));
        }
    }
    let (hk, wk): (Vec<String>, Vec<String>) = (hd.iter().map(|(k, _)| k.clone()).collect(), wd.iter().map(|(k, _)| k.clone()).collect());
    if order_differs(&hk, &wk) {
        note(&mut out, "the dimensions' order".into());
    }
    let cube_list = |a: &Value| -> Vec<(String, Value)> {
        let names: Vec<Value> = a["dimensions"].as_array().into_iter().flatten().map(|d| d["name"].clone()).collect();
        a["cubes"].as_array().into_iter().flatten().map(|c| {
            let mut x = c.clone();
            x["dims"] = Value::Array(c["dims"].as_array().into_iter().flatten().map(|i| names[i.as_u64().unwrap_or_default() as usize].clone()).collect());
            if let Some(i) = c.get("of").and_then(|o| o.as_u64()) {
                x["of"] = names[i as usize].clone();
            }
            (normalise(c["name"].as_str().unwrap_or_default()), x)
        }).collect()
    };
    let (hc, wc) = (cube_list(ha), cube_list(wa));
    for (_, w, hv) in paired(&wc, &hc) {
        if w != hv {
            note(&mut out, format!("cube '{}'", w.or(hv).unwrap()["name"].as_str().unwrap_or_default()));
        }
    }
    let (hk, wk): (Vec<String>, Vec<String>) = (hc.iter().map(|(k, _)| k.clone()).collect(), wc.iter().map(|(k, _)| k.clone()).collect());
    if order_differs(&hk, &wk) {
        note(&mut out, "the cubes' order".into());
    }
    if out.is_empty() {
        // the same by name: ids or the engine's view differ
        let (hd2, hc2) = (named_items(&hm["dims"]), named_items(&hm["cubes"]));
        for (key, d) in named_items(&wm["dims"]) {
            if find_named(&hd2, &key) != Some(d) {
                note(&mut out, format!("dimension '{}'", d["name"].as_str().unwrap_or_default()));
            }
        }
        for (key, c) in named_items(&wm["cubes"]) {
            if find_named(&hc2, &key) != Some(c) {
                note(&mut out, format!("cube '{}'", c["name"].as_str().unwrap_or_default()));
            }
        }
        if out.is_empty() {
            note(&mut out, "the model".into());
        }
    }
    out
}

// ----- the incremental path (8a.5) ---------------------------------------------------------------

/// NIISA_REBUILD=1: structure changes always rebuild the sandbox's engine from its inputs (the
/// 8a.3 path), for comparison with the incremental one.
pub(crate) fn phase(name: &str, t: std::time::Instant) {
    if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
        eprintln!("phase {name}: {:.3}s rss {} MB", t.elapsed().as_secs_f64(), crate::memory::resident_bytes() >> 20);
    }
}

pub(crate) fn rebuild_only() -> bool {
    std::env::var("NIISA_REBUILD").is_ok_and(|v| v == "1")
}

/// A compiled rule as model.json has it, without its rank (which moves when another rule is
/// added before it).
fn reads_structure(e: &crate::model::Expr) -> bool {
    let mut found = false;
    e.each_call(&mut |f| found |= f.spec().reads_structure);
    found
}

fn rule_shape(r: &Value) -> Value {
    let mut r = r.clone();
    if let Some(o) = r.as_object_mut() {
        o.shift_remove("rank");
    }
    r
}

/// Per cube of the new model, per rule: must it be calculated again? A rule is dirty when it
/// is new or compiles differently (its target, references or expression, ids included), or
/// reads a cube where a dirty or removed rule calculates, or where cells were dropped (an
/// element or cube taken back), until nothing more changes.
fn dirty_rules(before: &Value, after: &Value, runtime: &crate::model::Model, old: &crate::model::Model, same_ids: bool, dropped: &[bool], renamed: &[bool]) -> Vec<Vec<bool>> {
    dirty_rules_new(before, after, runtime, old, same_ids, dropped, None, renamed).0
}

/// dirty_rules, and (Dec 9, step 2b) with `xs` (new_elements: the change only adds elements
/// that hold nothing) the rules calculated again only because of them: a rule of constants or
/// driven from another cube that fans over the new leaves, or whose compiled form differs only
/// at them (its target, a parent table). Those are not dirty: their cells carry over, and only
/// their cells at the new elements are looked at (Engine::gives_new_cells).
#[allow(clippy::type_complexity)]
fn dirty_rules_new(before: &Value, after: &Value, runtime: &crate::model::Model, old: &crate::model::Model, same_ids: bool, dropped: &[bool],
                   ch: Option<&ElemChange>, renamed: &[bool]) -> (Vec<Vec<bool>>, Vec<Vec<bool>>) {
    let xs: Option<&[Vec<bool>]> = ch.map(|c| c.xs.as_slice());
    let mut new_only: Vec<Vec<bool>> = Vec::new();
    let hier = match ch {
        // element_changes allows only elements added or taken away that hold nothing
        Some(_) => vec![false; runtime.dims.len()],
        None => hierarchy_changed(old, runtime, same_ids, None),
    };
    let cube_rules = |m: &Value, name: &str| -> Vec<Value> {
        m.as_array().into_iter().flatten().find(|c| c["name"] == name)
            .map(|c| c["rules"].as_array().cloned().unwrap_or_default()).unwrap_or_default()
    };
    let mut dirty: Vec<Vec<bool>> = Vec::new();
    let mut changed: Vec<(usize, Vec<Option<Vec<bool>>>)> = Vec::new();
    for (ci, cube) in runtime.cubes.iter().enumerate() {
        let was = cube_rules(before, &cube.name);
        let now = cube_rules(after, &cube.name);
        let old_cube = old.cubes.iter().find(|c| c.name == cube.name);
        let old_rule = |name: &str| old_cube.and_then(|c| c.rules.iter().find(|r| r.name == name));
        // A rule of constants, or one driven from another cube, covers or fans over the leaves of
        // its cube's dimensions (4b.0): new leaves there mean new rule cells.
        let oi = old.cubes.iter().position(|c| c.name == cube.name);
        let leaves_changed = oi.is_none_or(|oi| {
            (0..cube.dims.len()).any(|p| {
                p >= old.ndims(oi) || runtime.dim(ci, p).name != old.dim(oi, p).name || runtime.dim(ci, p).leaves != old.dim(oi, p).leaves
            })
        });
        let log = std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1");
        let mut only: Vec<bool> = vec![false; cube.rules.len()];
        let own: Vec<bool> = cube.rules.iter().enumerate().map(|(ri, r)| {
            let shape_any = was.iter().find(|x| x["name"] == r.name.as_str()).is_none_or(|p| rule_shape(p) != rule_shape(&now[ri]));
            let shape = shape_any && xs.is_none_or(|xs| was.iter().find(|x| x["name"] == r.name.as_str())
                .is_none_or(|p| shape_in(p, runtime, ci, ch.map(|c| c.map.as_slice()), Some(xs)) != shape_in(&now[ri], runtime, ci, None, Some(xs))));
            // isleaf, level, isancestor: the hierarchy they read may have changed (4b.2b).
            // Dec 9: and a total whose leaves changed (an element moved, or given another parent).
            // and lastleaf, whose last leaf an element added or taken away can change
            // Dec 10: and a text or number naming an element of a dimension whose names changed
            // (a rename, or a delete giving its name up): it may name another element, or none.
            let structure = reads_structure(&r.expr) || reads_changed_total(runtime, r, &hier) || (ch.is_some() && reads_leaves(r))
                || runtime.rule_looks_up(ci, r, renamed);
            let leaves = leaves_changed && (r.cond.everywhere() || r.refs.iter().any(|rf| !rf.same_cube));
            if log && (shape || structure || leaves) {
                eprintln!("dirty: {}/{}: shape {shape} structure {structure} leaves {leaves}", cube.name, r.name);
                if shape {
                    if let Some(p) = was.iter().find(|x| x["name"] == r.name.as_str()) {
                        let (a, b) = (rule_shape(p), rule_shape(&now[ri]));
                        for (k, v) in b.as_object().into_iter().flatten() {
                            if a.get(k) != Some(v) {
                                match (a.get(k).and_then(|x| x.as_array()), v.as_array()) {
                                    (Some(x), Some(y)) => for (i, (p, q)) in x.iter().zip(y).enumerate() {
                                        if p != q {
                                            eprintln!("dirty:   {k}[{i}] differs: was {p} now {q}");
                                        }
                                    },
                                    _ => eprintln!("dirty:   {k} differs: was {} now {}", a.get(k).map(|x| x.to_string()).unwrap_or_default().chars().take(300).collect::<String>(),
                                                   v.to_string().chars().take(300).collect::<String>()),
                                }
                            }
                        }
                    }
                }
            }
            if xs.is_some() && !shape && !structure && (shape_any || leaves) && !reads_leaves(r) {
                if log {
                    eprintln!("dirty: {}/{}: only at new elements", cube.name, r.name);
                }
                only[ri] = true;
                return false;
            }
            shape || structure || leaves
        }).collect();
        // The first rule whose target holds a cell wins it: a rule is dirty too when a rule
        // that changed, or that moved ahead of it or out from ahead of it, can hold its cells.
        let mut flags = own.clone();
        for (ri, r) in cube.rules.iter().enumerate() {
            if flags[ri] {
                continue;
            }
            let at = was.iter().position(|x| x["name"] == r.name.as_str()).unwrap_or(0);
            let ahead_was: Vec<&str> = was[..at].iter().filter_map(|x| x["name"].as_str()).collect();
            let ahead_now: Vec<&str> = cube.rules[..ri].iter().map(|x| x.name.as_str()).collect();
            let mut others: Vec<&crate::model::Rule> = Vec::new();
            for n in ahead_was.iter().filter(|n| !ahead_now.contains(n)) {
                others.extend(old_rule(n));
            }
            for (k, x) in cube.rules[..ri].iter().enumerate() {
                if own[k] || !ahead_was.contains(&x.name.as_str()) {
                    others.push(x);
                    others.extend(old_rule(&x.name));
                }
            }
            flags[ri] = others.iter().any(|x| !same_ids || overlaps(x, r));
            if flags[ri] && log {
                eprintln!("dirty: {}/{}: a rule ahead changed", cube.name, r.name);
            }
        }
        // What changed in this cube: the targets of rules taken out, and of dirty ones (old and new).
        let all = || vec![None; cube.dims.len()];
        if dropped[ci] {
            changed.push((ci, all()));
        }
        for x in &was {
            let name = x["name"].as_str().unwrap_or_default();
            let gone = !cube.rules.iter().any(|r| r.name == name);
            let redone = cube.rules.iter().position(|r| r.name == name).is_some_and(|k| flags[k]);
            if gone || redone {
                changed.push((ci, match old_rule(name) { Some(o) if same_ids => o.target.clone(), _ => all() }));
            }
        }
        for (ri, r) in cube.rules.iter().enumerate() {
            if flags[ri] {
                changed.push((ci, r.target.clone()));
            }
        }
        dirty.push(flags);
        new_only.push(only);
    }
    // Then every rule that reads a changed region, until nothing more changes.
    let mut seen = 0;
    while seen < changed.len() {
        let upto = changed.len();
        for (ci, cube) in runtime.cubes.iter().enumerate() {
            for (ri, r) in cube.rules.iter().enumerate() {
                if !dirty[ci][ri] && changed[seen..upto].iter().any(|(c, region)| reads(runtime, ci, r, *c, region)) {
                    if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
                        eprintln!("dirty: {}/{}: reads a changed region", cube.name, r.name);
                    }
                    dirty[ci][ri] = true;
                    changed.push((ci, r.target.clone()));
                }
            }
        }
        seen = upto;
    }
    for (d, o) in dirty.iter().zip(new_only.iter_mut()) {
        for (x, y) in d.iter().zip(o.iter_mut()) {
            *y &= !*x;
        }
    }
    (dirty, new_only)
}

/// Dec 9: per dimension of `new`, whether its hierarchy changed: an element's children, or whether
/// it is a leaf (elements `xs` marks aside: new ones under new or old totals, which hold nothing,
/// change no total's value). Every dimension when the ids changed (the rules compile to other
/// ids then, and are dirty for that).
fn hierarchy_changed(old: &crate::model::Model, new: &crate::model::Model, same_ids: bool, xs: Option<&[Vec<bool>]>) -> Vec<bool> {
    new.dims.iter().enumerate().map(|(d, n)| {
        let Some(o) = old.dims.iter().find(|o| o.name == n.name) else { return true };
        if !same_ids {
            return true;
        }
        let marked = |e: u32| xs.and_then(|x| x.get(d)).is_some_and(|x| x.get(e as usize).copied().unwrap_or(false));
        let on = o.n().min(n.n());
        (0..n.n()).any(|e| {
            if e >= on {
                return !marked(e as u32) || n.children[e].iter().any(|(c, _)| !marked(*c));
            }
            if o.is_leaf[e] != n.is_leaf[e] && !marked(e as u32) {
                return true;
            }
            let (oc, nc) = (&o.children[e], &n.children[e]);
            nc.len() < oc.len() || nc[..oc.len()] != oc[..] || nc[oc.len()..].iter().any(|(c, _)| !marked(*c))
        }) || o.n() > n.n()
    }).collect()
}

/// Dec 9: whether a rule reads a total of a dimension whose hierarchy changed (`hier`): a total it
/// names, an element a lookup gives (parent, prev, next, an attribute), or another cube's
/// dimension it neither shares nor names (read at its default element, often a total).
fn reads_changed_total(model: &crate::model::Model, r: &crate::model::Rule, hier: &[bool]) -> bool {
    r.refs.iter().any(|f| {
        let dims = &model.cubes[f.cube].dims;
        (0..dims.len()).any(|q| {
            if !hier.get(dims[q]).copied().unwrap_or(true) {
                return false;
            }
            if let Some(&(_, e)) = f.overrides.iter().find(|o| o.0 == q) {
                return !model.dims[dims[q]].is_leaf[e as usize];
            }
            if f.lookups.iter().any(|l| l.0 == q) {
                return true;
            }
            !f.same_cube && !f.shared.iter().any(|s| s.0 == q)
        })
    })
}

/// NIISA_NO_NEW_ONLY=1: every rule a change of leaves touches is worked out again in full (the
/// way before step 2b, for comparison).
fn no_new_only() -> bool {
    std::env::var("NIISA_NO_NEW_ONLY").is_ok_and(|v| v == "1")
}

/// Whether a rule reads which leaf comes last (lastleaf): a new last leaf changes that even
/// where it holds nothing. (avgleaves and countleaves count only the leaves that hold a value,
/// Engine::leaves.)
fn reads_leaves(r: &crate::model::Rule) -> bool {
    fn has(e: &crate::model::Expr) -> bool {
        use crate::model::Expr;
        match e {
            Expr::Leaves(crate::model::LeafFn::Last, ..) => true,
            Expr::Bin(_, l, r) => has(l) || has(r),
            Expr::Neg(x) | Expr::Lookup(x, _) => has(x),
            Expr::Call(_, a) => a.iter().any(has),
            _ => false,
        }
    }
    has(&r.expr) || r.refs.iter().any(|f| f.lookups.iter().any(|(_, e)| has(e)))
}

/// Dec 9 (step 2b): a rule's compiled form (export_cubes) with what it says about the elements
/// `xs` marks taken out: the leaves of its target there, and the pairs of its parent, prev and
/// next tables that name one. Two forms the same this way differ only at marked elements.
///
/// Dec 9 (step 3): with `map` (per dimension, each old element's new number, None: taken away),
/// a form compiled against the old numbers is first put into the new ones: elements taken away
/// leave the target and the tables; a reference or an element named that is gone makes the
/// form Null (it differs from any other).
fn shape_in(r: &Value, model: &crate::model::Model, ci: usize, map: Option<&[Vec<Option<u32>>]>, xs: Option<&[Vec<bool>]>) -> Value {
    let dims = &model.cubes[ci].dims;
    let dim_at = |c: usize, p: u64| model.cubes.get(c).and_then(|cube| cube.dims.get(p as usize)).copied();
    // the element's number in the new model, None when it is gone
    let to = |d: Option<usize>, e: u64| -> Option<u64> {
        match (map, d) {
            (Some(m), Some(d)) => m.get(d).and_then(|ids| ids.get(e as usize)).copied().flatten().map(u64::from),
            _ => Some(e),
        }
    };
    let marked = |d: Option<usize>, e: u64| d.is_some_and(|d| xs.and_then(|x| x.get(d)).is_some_and(|x| x.get(e as usize).copied().unwrap_or(false)));
    let mut r = rule_shape(r);
    if let Some(t) = r.get_mut("target").and_then(|t| t.as_array_mut()) {
        for entry in t.iter_mut() {
            let d = dim_at(ci, entry[0].as_u64().unwrap_or(u64::MAX));
            if let Some(ids) = entry.get_mut(1).and_then(|x| x.as_array_mut()) {
                let mut now: Vec<u64> = ids.iter().filter_map(|e| to(d, e.as_u64().unwrap_or(u64::MAX))).filter(|&e| !marked(d, e)).collect();
                now.sort_unstable();
                *ids = now.into_iter().map(|e| json!(e)).collect();
            }
        }
    }
    let mut gone = false;
    if let Some(refs) = r.get_mut("refs").and_then(|x| x.as_array_mut()) {
        for f in refs.iter_mut() {
            let c = f.get("cube").and_then(|x| x.as_u64()).unwrap_or(u64::MAX) as usize;
            if let Some(ov) = f.get_mut("overrides").and_then(|x| x.as_array_mut()) {
                for pair in ov.iter_mut() {
                    let d = dim_at(c, pair[0].as_u64().unwrap_or(u64::MAX));
                    match to(d, pair[1].as_u64().unwrap_or(u64::MAX)) {
                        Some(e) => pair[1] = json!(e),
                        None => gone = true,
                    }
                }
            }
        }
    }
    fn walk(v: &mut Value, f: &dyn Fn(&mut serde_json::Map<String, Value>) -> bool) -> bool {
        let mut gone = false;
        match v {
            Value::Object(o) => {
                gone |= f(o);
                for (_, x) in o.iter_mut() {
                    gone |= walk(x, f);
                }
            }
            Value::Array(a) => a.iter_mut().for_each(|x| gone |= walk(x, f)),
            _ => {}
        }
        gone
    }
    gone |= walk(&mut r, &|o| {
        let d = o.get("p").and_then(|x| x.as_u64()).and_then(|p| dims.get(p as usize)).copied();
        match o.get("t").and_then(|t| t.as_str()) {
            Some("parent") => {
                if let Some(of) = o.get_mut("of").and_then(|x| x.as_array_mut()) {
                    let mut now: Vec<(u64, u64)> = of.iter().filter_map(|pair| {
                        let a = to(d, pair[0].as_u64().unwrap_or(u64::MAX))?;
                        let b = to(d, pair[1].as_u64().unwrap_or(u64::MAX))?;
                        (!marked(d, a) && !marked(d, b)).then_some((a, b))
                    }).collect();
                    now.sort_unstable();
                    *of = now.into_iter().map(|(a, b)| json!([a, b])).collect();
                }
                false
            }
            Some("elem") => match o.get("e").and_then(|x| x.as_u64()) {
                Some(e) => match to(d, e) {
                    Some(n) => {
                        o.insert("e".into(), json!(n));
                        false
                    }
                    None => true,
                },
                None => false,
            },
            _ => false,
        }
    });
    if gone { Value::Null } else { r }
}

/// Dec 9 (steps 2b and 3): what a change does to the elements, when all it does is add elements
/// and take away elements that hold nothing (the caller has checked those: no cell dropped,
/// and grown leaves hold nothing). `xs`: per dimension of the new model, the elements new to it
/// and the old ones that turned from leaf to total or back; `map`: per dimension, each old
/// element's new number (None: taken away); `grown`: old leaves now totals (old numbers), which
/// the caller checks hold nothing.
pub(crate) struct ElemChange {
    pub(crate) xs: Vec<Vec<bool>>,
    pub(crate) map: Vec<Vec<Option<u32>>>,
    pub(crate) grown: Vec<(usize, u32)>,
    /// elements the change deletes (old numbers), which the caller checks hold nothing
    pub(crate) gone: Vec<(usize, u32)>,
}

/// None unless that is all the change does: every cube keeps its place and dimensions, every
/// surviving element its children (those taken away aside, new ones after them), and new
/// elements hold only new elements.
///
/// A delete keeps the element's number (it is only marked deleted): `deleting` marks, per
/// dimension, the elements this change deletes; they count as taken away (leaves only: a total
/// deleted takes what was under it out of the totals above it).
fn element_changes(old: &crate::model::Model, new: &crate::model::Model, mv: &Move, deleting: &[Vec<bool>]) -> Option<ElemChange> {
    if old.dims.len() != new.dims.len() || old.cubes.len() != new.cubes.len() {
        return None;
    }
    for (c, (a, b)) in old.cubes.iter().zip(&new.cubes).enumerate() {
        if a.dims != b.dims || mv.cube_of(c) != Some(c) || mv.reshaped(c) {
            return None;
        }
    }
    let mut any = false;
    let mut grown = Vec::new();
    let mut gone = Vec::new();
    let mut xs = Vec::with_capacity(new.dims.len());
    let mut maps = Vec::with_capacity(new.dims.len());
    for (d, (o, n)) in old.dims.iter().zip(&new.dims).enumerate() {
        if normalise(&o.name) != normalise(&n.name) {
            return None;
        }
        let (on, nn) = (o.n(), n.n());
        let del = |e: usize| deleting.get(d).is_some_and(|x| x.get(e).copied().unwrap_or(false));
        let map: Vec<Option<u32>> = (0..on as u32).map(|e| mv.elem(d, e).filter(|&x| (x as usize) < nn && !del(x as usize))).collect();
        for e in 0..on {
            if map[e].is_none() && mv.elem(d, e as u32).is_some_and(|x| del(x as usize)) {
                // a total deleted leaves what was under it out of the totals above it
                if !o.is_leaf[e] {
                    return None;
                }
                gone.push((d, e as u32));
            }
        }
        let mut hit: Vec<bool> = (0..nn).map(del).collect();
        for (e, m) in map.iter().enumerate() {
            match m {
                Some(x) => {
                    if hit[*x as usize] && !del(*x as usize) {
                        return None;
                    }
                    hit[*x as usize] = true;
                    any |= *x as usize != e;
                }
                None => any = true,
            }
        }
        let mut x: Vec<bool> = hit.iter().map(|&h| !h).collect();
        // a deleted element is no new one
        for (e, flag) in x.iter_mut().enumerate() {
            if del(e) {
                *flag = false;
            }
        }
        any |= x.iter().any(|&v| v);
        for e in 0..on {
            let Some(e2) = map[e] else { continue };
            let e2 = e2 as usize;
            if o.is_leaf[e] && !n.is_leaf[e2] {
                // a leaf now a total: it must hold nothing (the caller checks)
                x[e2] = true;
                any = true;
                grown.push((d, e as u32));
            } else if !o.is_leaf[e] && n.is_leaf[e2] {
                // a total a leaf again (its last child gone, or an undo): a companion can keep
                // an input at a total that was a leaf, which element_holds does not see
                return None;
            }
            let want: Vec<(u32, crate::num::Q)> = o.children[e].iter().filter_map(|(c, w)| map[*c as usize].map(|c2| (c2, *w))).collect();
            let got = &n.children[e2];
            if got.len() < want.len() || got[..want.len()] != want[..] || got[want.len()..].iter().any(|(c, _)| hit[*c as usize]) {
                return None;
            }
        }
        // a new element over old ones would count them again in the totals above it
        if (0..nn).any(|e| !hit[e] && n.children[e].iter().any(|(c, _)| hit[*c as usize] && !del(*c as usize))) {
            return None;
        }
        xs.push(x);
        maps.push(map);
    }
    any |= !gone.is_empty();
    any.then_some(ElemChange { xs, map: maps, grown, gone })
}

/// Whether rule `r` (of cube `ci`) can read a cell of cube `c` in `region` (per position, the
/// elements it covers; None: all), through any of its references.
fn reads(model: &crate::model::Model, ci: usize, r: &crate::model::Rule, c: usize, region: &[Option<Vec<bool>>]) -> bool {
    r.refs.iter().any(|f| f.cube == c && (0..model.ndims(c)).all(|p| {
        let read: Option<Vec<bool>> = if let Some(&(_, e)) = f.overrides.iter().find(|o| o.0 == p) {
            let dim = model.dim(c, p);
            Some((0..dim.n() as u32).map(|x| dim.is_under(x, e)).collect())
        } else if f.same_cube {
            r.target[p].clone()
        } else if let Some(&(_, b)) = f.shared.iter().find(|s| s.0 == p) {
            if model.cubes[c].dims[p] == model.cubes[ci].dims[b] { r.target[b].clone() } else { None }
        } else {
            None
        };
        match (&read, &region[p]) {
            (Some(x), Some(y)) => x.iter().zip(y).any(|(a, b)| *a && *b),
            _ => true,
        }
    }))
}

/// Whether two rules can calculate the same leaf cell (their leaf targets meet on every
/// position). Element ids must be the same in both models.
fn overlaps(a: &crate::model::Rule, b: &crate::model::Rule) -> bool {
    a.leaves && b.leaves && a.target.iter().zip(&b.target).all(|(x, y)| match (x, y) {
        (Some(x), Some(y)) => x.iter().zip(y).any(|(p, q)| *p && *q),
        _ => true,
    })
}


// ----- naming rules (stage plan, Nov 26; api.py check_new_names) ------------------------------

/// The longest name a person may give.
pub(crate) const NAME_LIMIT: usize = 255;

/// (what, owning dimension or "", name) for every name a person gave, in model order.
pub(crate) fn model_names(m: &crate::meta::Meta) -> Vec<(&'static str, String, String)> {
    let mut out = Vec::new();
    for d in m.dimensions.iter().filter(|d| !d.deleted && !normalise(&d.name).starts_with("#_")) {
        out.push(("dimension", String::new(), d.name.clone()));
        out.extend(d.hierarchies.iter().map(|(h, _)| ("hierarchy", d.name.clone(), h.clone())));
        out.extend(d.elements.iter().filter(|e| !e.deleted).map(|e| ("element", d.name.clone(), e.name.clone())));
        out.extend(d.attributes.iter().filter(|a| !d.attr_gone(&a.0)).map(|a| ("attribute", d.name.clone(), a.0.clone())));
    }
    out.extend(m.cubes.iter().filter(|c| (c.kind == "model" || c.kind == "link") && !c.deleted).map(|c| ("cube", String::new(), c.name.clone())));
    out
}

/// Why a new name is refused, with what to do (api.py name_problem).
pub(crate) fn name_problem(what: &str, owner: &str, name: &str) -> Option<(String, String)> {
    let n = name.chars().count();
    let cut: String = if n <= 40 { name.to_string() } else { name.chars().take(40).collect::<String>() + "…" };
    let of = if owner.is_empty() { String::new() } else { format!(" of dimension '{owner}'") };
    let label = format!("{}{} {}{of}", what[..1].to_uppercase(), &what[1..], crate::write::py_str_repr(&cut));
    if name.trim().is_empty() {
        let a = if "aeiou".contains(&what[..1]) { "An" } else { "A" };
        return Some((format!("{a} {what}{of} has an empty name."), "Give every name at least one letter, digit or sign; blank names are refused.".into()));
    }
    if normalise(name).starts_with("#_") {
        return Some((format!("{label} starts with '#_', which is reserved for the names niisa generates."), "Choose a name that does not start with '#_'.".into()));
    }
    if n > NAME_LIMIT {
        return Some((format!("{label} is {n} characters long; names are at most {NAME_LIMIT}."), "Shorten it; a description or a text attribute can hold the longer text.".into()));
    }
    let mut depth = 0i64;
    for ch in name.chars() {
        depth += match ch { '[' => 1, ']' => -1, _ => 0 };
        if depth < 0 {
            break;
        }
    }
    let wrapped = |a: char, b: char| name.starts_with(a) && name.ends_with(b);
    if depth != 0 || wrapped('[', ']') || wrapped('{', '}') {
        return Some((format!("{label} has brackets a rule would read as its own: square brackets that do not pair up, or a name wholly in [ ] or {{ }}."),
                     "Use round brackets, or pair the square ones inside the name, as in 'Plan [draft] 2027'.".into()));
    }
    None
}

/// Refuse the first name `new` has that `old` does not and the naming rules refuse.
///
/// Dec 25 (1M-element changes): an element that holds exactly the name its id held in the same
/// dimension of `old` is one `old` has, so it is passed by one comparison; any other name is put
/// to the naming rules first, and only a refused one is looked for among `old`'s names (the
/// index of every name took 1 s at 1M elements). The same name is refused as before: the first,
/// in model_names order, that `old` does not have and the rules refuse. NIISA_FULL_NAMES=1 checks
/// the old way, by an index of every name.
pub(crate) fn check_new_names(old: &crate::meta::Meta, new: &crate::meta::Meta) -> Res<()> {
    let index = || -> std::collections::HashSet<(&str, String, String)> {
        model_names(old).into_iter().map(|(w, o, n)| (w, normalise(&o), normalise(&n))).collect()
    };
    if std::env::var("NIISA_FULL_NAMES").is_ok_and(|v| v == "1") {
        let had = index();
        for (what, owner, name) in model_names(new) {
            if had.contains(&(what, normalise(&owner), normalise(&name))) {
                continue;
            }
            if let Some((problem, fix)) = name_problem(what, &owner, &name) {
                return Err(structure_err(problem, vec![], fix));
            }
        }
        return Ok(());
    }
    let had = std::cell::OnceCell::new();
    let check = |what: &'static str, owner: &str, name: &str| -> Res<()> {
        let Some((problem, fix)) = name_problem(what, owner, name) else { return Ok(()) };
        if had.get_or_init(index).contains(&(what, normalise(owner), normalise(name))) {
            return Ok(());
        }
        Err(structure_err(problem, vec![], fix))
    };
    // model_names' order and filters, without copying the names
    for (di, d) in new.dimensions.iter().enumerate().filter(|(_, d)| !d.deleted && !normalise(&d.name).starts_with("#_")) {
        check("dimension", "", &d.name)?;
        for (h, _) in &d.hierarchies {
            check("hierarchy", &d.name, h)?;
        }
        let was = old.dimensions.get(di).filter(|od| od.name == d.name && !od.deleted);
        for (i, e) in d.elements.iter().enumerate().filter(|(_, e)| !e.deleted) {
            if was.and_then(|od| od.elements.get(i)).is_some_and(|oe| !oe.deleted && oe.name == e.name) {
                continue;
            }
            check("element", &d.name, &e.name)?;
        }
        for a in d.attributes.iter().filter(|a| !d.attr_gone(&a.0)) {
            check("attribute", &d.name, &a.0)?;
        }
    }
    for c in new.cubes.iter().filter(|c| (c.kind == "model" || c.kind == "link") && !c.deleted) {
        check("cube", "", &c.name)?;
    }
    Ok(())
}

// ----- many moves in one pass (bulk moves, Nov 26; structure.py _move_run, apply_all) -------------
// A load that moves thousands of elements makes a run of move_element operations; one by one,
// each scans and splices the dimension's outlines. move_run applies a run in one pass with the
// same result (the outlines as trees with a name index, the consolidations as linked children,
// written back once), or gives up before changing anything (None) and the run goes one by one.

/// Runs shorter than this go one by one (the pass costs a parse of the dimension).
pub(crate) const MOVE_RUN: usize = 8;
const NIL: usize = usize::MAX;

struct Node {
    raw: String,
    parent: usize,
    prev: usize,
    next: usize,
    first: usize,
    last: usize,
}

struct Tree {
    n: Vec<Node>,
}

impl Tree {
    fn node(&mut self, raw: String) -> usize {
        self.n.push(Node { raw, parent: NIL, prev: NIL, next: NIL, first: NIL, last: NIL });
        self.n.len() - 1
    }
    fn unlink(&mut self, x: usize) {
        let (p, prev, next) = (self.n[x].parent, self.n[x].prev, self.n[x].next);
        if prev != NIL { self.n[prev].next = next } else { self.n[p].first = next }
        if next != NIL { self.n[next].prev = prev } else { self.n[p].last = prev }
        self.n[x].parent = NIL;
        self.n[x].prev = NIL;
        self.n[x].next = NIL;
    }
    fn insert_before(&mut self, b: usize, x: usize) {
        let (p, prev) = (self.n[b].parent, self.n[b].prev);
        self.n[x].parent = p;
        self.n[x].prev = prev;
        self.n[x].next = b;
        if prev != NIL { self.n[prev].next = x } else { self.n[p].first = x }
        self.n[b].prev = x;
    }
    fn append(&mut self, p: usize, x: usize) {
        let last = self.n[p].last;
        self.n[x].parent = p;
        self.n[x].prev = last;
        self.n[x].next = NIL;
        if last != NIL { self.n[last].next = x } else { self.n[p].first = x }
        self.n[p].last = x;
    }
    fn subtree(&self, x: usize) -> Vec<usize> {
        let mut out = Vec::new();
        let mut stack = vec![x];
        while let Some(y) = stack.pop() {
            out.push(y);
            let mut kids = Vec::new();
            let mut c = self.n[y].first;
            while c != NIL {
                kids.push(c);
                c = self.n[c].next;
            }
            stack.extend(kids.into_iter().rev());
        }
        out
    }
    /// The node's outline lines and those under it, `depth` levels in.
    fn lines_of(&self, x: usize, depth: usize, out: &mut Vec<String>) {
        let mut stack = vec![(x, depth)];
        while let Some((y, d)) = stack.pop() {
            out.push(format!("{}{}", "  ".repeat(d), self.n[y].raw));
            let mut kids = Vec::new();
            let mut c = self.n[y].first;
            while c != NIL {
                kids.push(c);
                c = self.n[c].next;
            }
            stack.extend(kids.into_iter().rev().map(|k| (k, d + 1)));
        }
    }
}

/// A consolidation's children as a linked list, keeping its form (object or list).
struct Kids {
    object: bool,
    items: std::collections::HashMap<String, (Value, Option<String>, Option<String>)>,
    head: Option<String>,
    tail: Option<String>,
}

impl Kids {
    fn new(children: &Value) -> Option<Kids> {
        let mut k = Kids { object: children.is_object(), items: Default::default(), head: None, tail: None };
        let entries: Vec<Value> = match children {
            Value::Object(m) => m.iter().map(|(n, w)| json!([n, w])).collect(),
            Value::Array(a) => a.clone(),
            _ => return None,
        };
        for e in entries {
            if !(e.is_string() || e.as_array().is_some_and(|a| a.first().is_some_and(|n| n.is_string()))) {
                return None;
            }
            if !k.add(e) {
                return None;
            }
        }
        Some(k)
    }
    /// Add last, or before the child named `before` if it is one.
    fn add_before(&mut self, entry: Value, before: Option<&str>) -> bool {
        let key = normalise(&cons_name(&entry));
        if self.items.contains_key(&key) {
            return false;
        }
        if let Some(b) = before.map(normalise).filter(|b| self.items.contains_key(b)) {
            let prev = self.items[&b].1.clone();
            self.items.insert(key.clone(), (entry, prev.clone(), Some(b.clone())));
            self.items.get_mut(&b).unwrap().1 = Some(key.clone());
            match prev {
                Some(p) => self.items.get_mut(&p).unwrap().2 = Some(key),
                None => self.head = Some(key),
            }
            return true;
        }
        self.add(entry)
    }
    fn add(&mut self, entry: Value) -> bool {
        let key = normalise(&cons_name(&entry));
        if self.items.contains_key(&key) {
            return false;
        }
        self.items.insert(key.clone(), (entry, self.tail.clone(), None));
        match &self.tail {
            Some(t) => self.items.get_mut(t).unwrap().2 = Some(key.clone()),
            None => self.head = Some(key.clone()),
        }
        self.tail = Some(key);
        true
    }
    fn remove(&mut self, key: &str) {
        let Some((_, prev, next)) = self.items.remove(key) else { return };
        match &prev {
            Some(p) => self.items.get_mut(p).unwrap().2 = next.clone(),
            None => self.head = next.clone(),
        }
        match &next {
            Some(n) => self.items.get_mut(n).unwrap().1 = prev,
            None => self.tail = prev,
        }
    }
    fn written(&self) -> Value {
        let mut out = Vec::new();
        let mut key = self.head.clone();
        while let Some(k) = key {
            let (e, _, next) = &self.items[&k];
            out.push(e.clone());
            key = next.clone();
        }
        if self.object {
            Value::Object(out.into_iter().map(|e| (cons_name(&e), e[1].clone())).collect())
        } else {
            Value::Array(out)
        }
    }
}

/// structure.py _move_run: a run of move_element operations on one dimension, as move_element
/// would apply them one by one, in one pass; what each replaced. None, changing nothing, when it
/// cannot.
fn move_run(dim: &mut Value, ops: &[Value]) -> Option<Vec<Value>> {
    for op in ops {
        let (f, t) = (op["from"].as_str(), op["to"].as_str());
        if op["last"].as_bool() == Some(true) || t.is_none() || op["element"].as_str().is_none()
            || f.zip(t).is_some_and(|(f, t)| normalise(f) == normalise(t))
        {
            return None;
        }
    }
    let mut tree = Tree { n: Vec::new() };
    let mut index: std::collections::HashMap<String, Vec<usize>> = Default::default();
    let mut tops: Vec<(String, usize)> = Vec::new();
    let hierarchies = dim.get("hierarchies").and_then(|h| h.as_object()).cloned();
    for (h, outline) in hierarchies.iter().flatten() {
        let outline = outline.as_array()?;
        let top = tree.node(String::new());
        tops.push((h.clone(), top));
        let mut stack: Vec<(i64, usize)> = vec![(-1, top)];
        for line in outline {
            let line = line.as_str()?;
            if is_blank(line) {
                return None;
            }
            let raw = line.trim_start_matches(' ');
            let lead = line.len() - raw.len();
            let d = (lead / 2) as i64;
            if lead % 2 != 0 || d > stack.last().unwrap().0 + 1 {
                return None;
            }
            while stack.last().unwrap().0 >= d {
                stack.pop();
            }
            let x = tree.node(raw.to_string());
            tree.append(stack.last().unwrap().1, x);
            index.entry(normalise(&outline_name(raw))).or_default().push(x);
            stack.push((d, x));
        }
    }
    let cons_in = dim.get("consolidations");
    if cons_in.is_some_and(|c| !c.is_object()) {
        return None;
    }
    let mut cons: Vec<(String, Kids)> = Vec::new();
    let mut keys: std::collections::HashMap<String, usize> = Default::default();
    for (k, children) in cons_in.and_then(|c| c.as_object()).into_iter().flatten() {
        if keys.insert(normalise(k), cons.len()).is_some() {
            return None;
        }
        cons.push((k.clone(), Kids::new(children)?));
    }
    let mut cons_made = cons_in.is_some();

    fn one(index: &std::collections::HashMap<String, Vec<usize>>, key: &str) -> Result<Option<usize>, ()> {
        match index.get(key).map(|v| v.as_slice()).unwrap_or(&[]) {
            [] => Ok(None),
            [x] => Ok(Some(*x)),
            _ => Err(()),
        }
    }
    // A block taken out of an outline is out of the index until it goes back into one: the
    // outlines are what one by one searches.
    let drop = |tree: &Tree, index: &mut std::collections::HashMap<String, Vec<usize>>, x: usize| {
        for y in tree.subtree(x) {
            if let Some(v) = index.get_mut(&normalise(&outline_name(&tree.n[y].raw))) {
                v.retain(|z| *z != y);
            }
        }
    };
    let add = |tree: &Tree, index: &mut std::collections::HashMap<String, Vec<usize>>, x: usize| {
        for y in tree.subtree(x) {
            index.entry(normalise(&outline_name(&tree.n[y].raw))).or_default().push(y);
        }
    };

    let mut out = Vec::with_capacity(ops.len());
    for op in ops {
        let el = op["element"].as_str().unwrap();
        let (frm, to, before_op) = (op["from"].as_str(), op["to"].as_str().unwrap(), op["before"].as_str());
        let ek = normalise(el);
        let (mut was, mut block) = (Value::Null, None::<usize>);
        if let Some(frm) = frm {
            let (mut found, mut weight, mut before) = (false, Value::Null, Value::Null);
            let p = one(&index, &normalise(frm)).ok()?;
            let e = one(&index, &ek).ok()?;
            if let (Some(p), Some(e)) = (p, e) {
                if tree.n[e].parent == p {
                    found = true;
                    weight = weight_of(&tree.n[e].raw);
                    let nx = tree.n[e].next;
                    before = if nx != NIL { json!(outline_name(&tree.n[nx].raw)) } else { Value::Null };
                    block = Some(e);
                    tree.unlink(e);
                    drop(&tree, &mut index, e);
                }
            }
            if let Some(&ki) = keys.get(&normalise(frm)) {
                let kids = &mut cons[ki].1;
                if let Some((c, _, next)) = kids.items.get(&ek).cloned() {
                    if !found {
                        found = true;
                        weight = match &c { Value::String(_) => json!(1), other => other[1].clone() };
                        before = next.map_or(Value::Null, |n| json!(cons_name(&kids.items[&n].0)));
                    }
                    kids.remove(&ek);
                }
            }
            if !found {
                return None; // one by one decides
            }
            was = json!({"weight": weight, "before": before});
        }
        let weight = if !op["weight"].is_null() { op["weight"].clone() } else if was.is_null() { json!(1) } else { was["weight"].clone() };
        let head = format!("{}{}", weight_prefix(&weight), block.map_or_else(|| el.to_string(), |b| outline_name(&tree.n[b].raw)));
        let (mut in_outline, mut listed) = (false, false);
        let p = one(&index, &normalise(to)).ok()?;
        if let Some(p) = p.filter(|&p| tree.n[p].first != NIL) {
            let b = match block {
                Some(b) => {
                    tree.n[b].raw = head.clone();
                    b
                }
                None => tree.node(head.clone()),
            };
            block = Some(b);
            match before_op.map(|n| one(&index, &normalise(n))).transpose().ok()?.flatten().filter(|&x| tree.n[x].parent == p) {
                Some(x) => tree.insert_before(x, b),
                None => tree.append(p, b),
            }
            add(&tree, &mut index, b);
            in_outline = true;
            listed = true;
        }
        if let Some(&ki) = keys.get(&normalise(to)) {
            let name = outline_name(&head);
            let kids = &mut cons[ki].1;
            let entry = if kids.object { json!([name, weight]) } else if is_one(&weight) { json!(name) } else { json!([name, weight]) };
            if !kids.add_before(entry, before_op) {
                return None;
            }
            listed = true;
        }
        if !listed {
            let name = outline_name(&head);
            keys.insert(normalise(to), cons.len());
            cons.push((to.to_string(), Kids::new(&json!([if is_one(&weight) { json!(name) } else { json!([name, weight]) }]))?));
            cons_made = true;
        }
        if !in_outline {
            if let Some(b) = block.filter(|&b| tree.n[b].first != NIL) {
                let mut lines = Vec::new();
                tree.lines_of(b, 0, &mut lines);
                let (_, nested) = consolidations_of(&lines);
                for (parent, kids) in nested {
                    if !keys.contains_key(&normalise(&parent)) {
                        keys.insert(normalise(&parent), cons.len());
                        cons.push((parent, Kids::new(&Value::Array(kids))?));
                        cons_made = true;
                    }
                }
            }
        }
        out.push(was);
    }
    if let Some(h) = dim.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
        for (name, top) in &tops {
            let mut lines = Vec::new();
            let mut c = tree.n[*top].first;
            while c != NIL {
                tree.lines_of(c, 0, &mut lines);
                c = tree.n[c].next;
            }
            h.insert(name.clone(), Value::Array(lines.into_iter().map(Value::String).collect()));
        }
    }
    if cons_made {
        dim["consolidations"] = Value::Object(cons.iter().map(|(k, kids)| (k.clone(), kids.written())).collect());
    }
    Some(out)
}

/// Runs of adds shorter than this go one by one.
pub(crate) const ADD_RUN: usize = 8;

/// Dec 8: a load's runs of adds or moves this long or longer are made in one rebuild (add_many,
/// move_many), not one each (a load of days under six months made six rebuilds of the model).
/// The document's one-pass edit keeps its own threshold (ADD_RUN, MOVE_RUN).
pub(crate) const LOAD_RUN: usize = 2;

/// structure.py _add_run (batched adds, Nov 26): a run of add_elements operations under existing
/// totals in one pass over each outline, with the same result as each in turn: a total's new
/// lines at the end of its subtree, in every outline that lists its children, in the order the
/// operations give them (a nested total closes first). A total no outline lists children of
/// gets them in consolidations. None (nothing changed) for what it does not handle: after, a new
/// hierarchy, standalone leaves, or a total the run itself adds.
fn add_run(dim: &mut Value, ops: &[Value]) -> Option<()> {
    use std::collections::{HashMap, HashSet};
    if ops.iter().any(|o| !o["hierarchy"].is_null() || o["under"].as_str().is_none() || !o["after"].is_null()) {
        return None;
    }
    let unders: HashSet<String> = ops.iter().map(|o| normalise(o["under"].as_str().unwrap())).collect();
    let added: HashSet<String> = ops.iter().flat_map(added_names).map(|n| normalise(&n)).filter(|n| unders.contains(n)).collect();
    if !added.is_empty() {
        let mut listed: HashSet<String> = HashSet::new();
        for outline in dim["hierarchies"].as_object().into_iter().flat_map(|h| h.values()) {
            for l in outline.as_array().into_iter().flatten().filter_map(|l| l.as_str()).filter(|l| !is_blank(l)) {
                listed.insert(normalise(&outline_name(l)));
            }
        }
        if let Some(cons) = dim["consolidations"].as_object() {
            for (k, kids) in cons {
                listed.insert(normalise(k));
                match kids {
                    Value::Object(m) => listed.extend(m.keys().map(|c| normalise(c))),
                    Value::Array(a) => listed.extend(a.iter().map(|c| normalise(&c.as_str().map(String::from).unwrap_or_else(|| c[0].as_str().map(String::from).unwrap_or_else(|| crate::compile::py_str_pub(&c[0])))))),
                    _ => {}
                }
            }
        }
        match &dim["elements"] {
            Value::Array(a) => listed.extend(a.iter().filter_map(|e| e.as_str()).map(normalise)),
            Value::Object(m) => listed.extend(m.keys().map(|e| normalise(e))),
            _ => {}
        }
        if added.iter().any(|n| !listed.contains(n)) {
            return None;
        }
    }
    let mut want: HashMap<String, Vec<String>> = HashMap::new();
    for o in ops {
        let lines = o["elements"].as_array().into_iter().flatten().filter_map(|l| l.as_str()).filter(|l| !is_blank(l)).map(String::from);
        want.entry(normalise(o["under"].as_str().unwrap())).or_default().extend(lines);
    }
    let mut placed: HashSet<String> = HashSet::new();
    if let Some(hierarchies) = dim.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
        for outline in hierarchies.values_mut() {
            let Some(lines) = outline.as_array_mut() else { continue };
            let old = std::mem::take(lines);
            let end = old.len(); // the outline's end, as an index of its own lines
            let mut out: Vec<Value> = Vec::with_capacity(old.len());
            let mut stack: Vec<(String, usize, usize)> = Vec::new(); // (total, depth, index of its line)
            let mut close = |out: &mut Vec<Value>, stack: &mut Vec<(String, usize, usize)>, at: usize, depth: Option<usize>| {
                while stack.last().is_some_and(|s| depth.is_none_or(|d| d <= s.1)) {
                    let (key, d, start) = stack.pop().unwrap();
                    if at > start + 1 {
                        let indent = " ".repeat(2 * (d + 1));
                        out.extend(want[&key].iter().map(|l| json!(format!("{indent}{l}"))));
                        placed.insert(key);
                    }
                }
            };
            for (i, v) in old.into_iter().enumerate() {
                if let Some(line) = v.as_str().filter(|l| !is_blank(l)) {
                    let d = outline_depth(line);
                    close(&mut out, &mut stack, i, Some(d));
                    let key = normalise(&outline_name(line));
                    if want.contains_key(&key) && !stack.iter().any(|s| s.0 == key) {
                        stack.push((key, d, i));
                    }
                }
                out.push(v);
            }
            // the outline's end closes every open total; one with lines after it lists children
            let mut closing = std::mem::take(&mut stack);
            while let Some((key, d, start)) = closing.pop() {
                if end > start + 1 {
                    let indent = " ".repeat(2 * (d + 1));
                    out.extend(want[&key].iter().map(|l| json!(format!("{indent}{l}"))));
                    placed.insert(key);
                }
            }
            *lines = out;
        }
    }
    // totals no outline lists children of: their children go in consolidations, in order, with the
    // keys found through one index (into_consolidations, one by one, searches them each time)
    let rest: Vec<(&str, Vec<String>)> = ops.iter().map(|o| o["under"].as_str().unwrap()).zip(ops)
        .filter(|(u, _)| !placed.contains(&normalise(u)))
        .map(|(u, o)| (u, o["elements"].as_array().into_iter().flatten().filter_map(|l| l.as_str()).filter(|l| !is_blank(l)).map(String::from).collect()))
        .collect();
    if !rest.is_empty() {
        let obj = dim.as_object_mut().unwrap();
        if !obj.get("consolidations").is_some_and(|c| c.is_object()) {
            obj.insert("consolidations".into(), json!({}));
        }
        let cons = obj["consolidations"].as_object_mut().unwrap();
        let mut keys: HashMap<String, String> = HashMap::new();
        for k in cons.keys() {
            keys.entry(normalise(k)).or_insert_with(|| k.clone());
        }
        for (under, lines) in rest {
            let (top, nested) = consolidations_of(&lines);
            let key = keys.get(&normalise(under)).cloned().unwrap_or_else(|| under.to_string());
            match cons.get_mut(&key) {
                Some(Value::Object(children)) => {
                    for pair in top {
                        children.insert(pair[0].as_str().unwrap().to_string(), pair[1].clone());
                    }
                }
                Some(Value::Array(children)) => children.extend(top),
                _ => {
                    cons.insert(key.clone(), Value::Array(top));
                }
            }
            keys.entry(normalise(&key)).or_insert(key);
            for (parent, kids) in nested {
                keys.entry(normalise(&parent)).or_insert_with(|| parent.clone());
                cons.insert(parent, Value::Array(kids));
            }
        }
    }
    for o in ops {
        for (name, meta) in o["metadata"].as_object().into_iter().flatten() {
            let holder = element_meta(dim, name).as_object_mut().unwrap();
            for (k, v) in meta.as_object().into_iter().flatten() {
                holder.insert(k.clone(), v.clone());
            }
        }
    }
    Some(())
}

/// structure.py apply_all: apply_to_document for each operation in order, runs of moves in one
/// dimension in one pass where they can be; what each replaced.
pub(crate) fn apply_all(doc: &mut Value, ops: &[Value]) -> Vec<Value> {
    let mut out = Vec::with_capacity(ops.len());
    let mut i = 0;
    while i < ops.len() {
        let op = &ops[i];
        let mut j = i;
        if op["op"] == "move_element" {
            let d = normalise(op["dimension"].as_str().unwrap_or_default());
            while j < ops.len() && ops[j]["op"] == "move_element" && normalise(ops[j]["dimension"].as_str().unwrap_or_default()) == d {
                j += 1;
            }
        } else if op["op"] == "add_elements" {
            let d = normalise(op["dimension"].as_str().unwrap_or_default());
            let under = |o: &Value| o["op"] == "add_elements" && o["under"].is_string() && o["hierarchy"].is_null() && o["after"].is_null();
            while j < ops.len() && under(&ops[j]) && normalise(ops[j]["dimension"].as_str().unwrap_or_default()) == d {
                j += 1;
            }
            if j - i >= ADD_RUN {
                let run: Vec<Value> = ops[i..j].iter().map(without_was).collect();
                let dim = named(&mut doc["dimensions"], &op["dimension"]);
                if add_run(dim, &run).is_some() {
                    out.extend(std::iter::repeat_n(Value::Null, j - i));
                } else {
                    out.extend(ops[i..j].iter().map(|o| apply_to_document(doc, o)));
                }
                i = j;
                continue;
            }
            j = i;
        }
        if op["op"] == "move_element" && j - i >= MOVE_RUN {
            let run: Vec<Value> = ops[i..j].iter().map(without_was).collect();
            let dim = named(&mut doc["dimensions"], &op["dimension"]);
            if let Some(was) = move_run(dim, &run) {
                out.extend(was);
                i = j;
                continue;
            }
            out.extend(ops[i..j].iter().map(|o| apply_to_document(doc, o)));
            i = j;
            continue;
        }
        out.push(apply_to_document(doc, op));
        i += 1;
    }
    out
}

/// Each name's index by its normalised form (the first, where two normalise alike, as a
/// search from the start finds).
fn name_index(names: &[String]) -> HashMap<String, u32> {
    let mut m = HashMap::with_capacity(names.len());
    for (i, n) in names.iter().enumerate() {
        m.entry(normalise(n)).or_insert(i as u32);
    }
    m
}

/// A set_metadata that sets only descriptions (fix 2), or a cube's order (restructure_cube): it
/// changes no number and no name, so a sandbox takes it without a rebuild and a commit without a
/// new engine.
pub(crate) fn is_label_op(op: &Value) -> bool {
    if is_reorder_op(op) {
        return true;
    }
    op["op"] == "set_metadata" && op["round"].is_null() && op["clear"].is_null()
        && op["set"].as_object().is_some_and(|m| !m.is_empty() && m.keys().all(|k| k == "description" || (k == "order" && op["target"].get("cube").is_some())))
}

/// Dec 9 (the user: structure changes that move nothing should cost nothing): a move of an
/// element to another place among its parent's children, nothing else (no weight, no other
/// parent): no cell, total or rule value changes (lastleaf aside: `Model::reads_last_leaf`), so,
/// like a description, it is a label: no rebuild. `before` names the child it goes before;
/// `last` (the undo of a move from the last place) puts it last.
pub(crate) fn is_reorder_op(op: &Value) -> bool {
    op["op"] == "move_element" && op["from"].is_string() && op["to"].is_string()
        && normalise(op["from"].as_str().unwrap_or_default()) == normalise(op["to"].as_str().unwrap_or_default())
        && op["weight"].is_null() && (op["before"].is_string() || op["last"] == json!(true))
        && op["move_to"].is_null() && op["clear"].is_null() && op["keep_value"].is_null()
}

/// Dec 10: an element rename, which a sandbox takes as a label where `Api::renames_as_label`
/// allows it (no rebuild): only a sandbox with no engine of its own, or one current with the
/// base, holds such a rename as a label; any other rename gave the sandbox its own engine.
pub(crate) fn is_name_label(op: &Value) -> bool {
    op["op"] == "rename" && op["kind"] == "element"
}

/// What a sandbox's meta takes as a label: descriptions, reorders and element renames. Link
/// caches keep their reads across `is_label_op` only (a link reads names).
pub(crate) fn is_sandbox_label(op: &Value) -> bool {
    is_label_op(op) || is_name_label(op)
}

/// An element renamed in a meta (its name and the name index); the rename that puts it back.
fn apply_rename(meta: &mut crate::meta::Meta, op: &Value) -> Value {
    let same = |a: &str, b: &Value| normalise(a) == normalise(b.as_str().unwrap_or_default());
    let Some(dim) = meta.dimensions.iter_mut().find(|x| same(&x.name, &op["dimension"]) && !x.deleted) else { return Value::Null };
    let (old, new) = (op["from"].as_str().unwrap_or_default(), op["to"].as_str().unwrap_or_default());
    if !dim.rename_element(old, new) {
        return Value::Null;
    }
    json!({"op": "rename", "kind": "element", "dimension": dim.name.clone(), "from": new, "to": old})
}

/// An element rename in an engine: its model's name (the ledger compiles read), the name index
/// lookups read, and the model's rename chain (as a rebuild's model carries it).
pub(crate) fn rename_in_engine<K: Key>(engine: &mut crate::engine::Engine<K>, op: &Value) {
    let key = normalise(op["dimension"].as_str().unwrap_or_default());
    let Some(d) = engine.model.dims.iter().position(|x| normalise(&x.name) == key) else { return };
    engine.rename_element(d, op["from"].as_str().unwrap_or_default(), op["to"].as_str().unwrap_or_default());
    engine.model.renames = engine.model.renames.then(&crate::renames::Renames::of(std::slice::from_ref(op)));
}

/// A label applied to a meta, and the operation that puts it back.
pub(crate) fn apply_label_undo(meta: &mut crate::meta::Meta, op: &Value) -> Value {
    if is_reorder_op(op) {
        return apply_reorder(meta, op);
    }
    if is_name_label(op) {
        return apply_rename(meta, op);
    }
    let was = apply_label(meta, op);
    json!({"op": "set_metadata", "target": op["target"].clone(), "set": was})
}

/// A reorder in a meta (the element's place among its parent's children; its parents keep
/// their order); the reorder that puts it back.
fn apply_reorder(meta: &mut crate::meta::Meta, op: &Value) -> Value {
    let same = |a: &str, b: &Value| normalise(a) == normalise(b.as_str().unwrap_or_default());
    let Some(dim) = meta.dimensions.iter_mut().find(|x| same(&x.name, &op["dimension"]) && !x.deleted) else { return Value::Null };
    let (Some(p), Some(e)) = (op["from"].as_str().and_then(|n| dim.find(n)), op["element"].as_str().and_then(|n| dim.find(n))) else { return Value::Null };
    let before = op["before"].as_str().and_then(|n| dim.find(n));
    let row = &mut dim.elements[p as usize].children;
    let Some(at) = row.iter().position(|c| c.0 == e) else { return Value::Null };
    let item = row.remove(at);
    let next = row.get(at).map(|c| c.0);
    let to = if op["last"] == json!(true) { row.len() } else { before.and_then(|b| row.iter().position(|c| c.0 == b)).unwrap_or(at) };
    row.insert(to, item);
    let name = |x: u32| json!(dim.elements[x as usize].name.clone());
    let mut back = json!({"op": "move_element", "dimension": dim.name.clone(), "element": name(e), "from": name(p), "to": name(p), "weight": null});
    match next {
        Some(n) => back["before"] = name(n),
        None => back["last"] = json!(true),
    }
    back
}

/// A reorder in a model (`Model::reorder`), as `apply_reorder` makes it in its meta.
pub(crate) fn apply_reorder_model(model: &mut crate::model::Model, meta: &crate::meta::Meta, op: &Value) {
    let same = |a: &str, b: &Value| normalise(a) == normalise(b.as_str().unwrap_or_default());
    let Some(dim) = meta.dimensions.iter().find(|x| same(&x.name, &op["dimension"]) && !x.deleted) else { return };
    let (Some(p), Some(e)) = (op["from"].as_str().and_then(|n| dim.find(n)), op["element"].as_str().and_then(|n| dim.find(n))) else { return };
    // The order the meta has now (apply_reorder ran first): the child after it, or last.
    let row = &dim.elements[p as usize].children;
    let next = row.iter().position(|c| c.0 == e).and_then(|i| row.get(i + 1)).map(|c| dim.elements[c.0 as usize].name.clone());
    model.reorder(&dim.name, &dim.elements[p as usize].name, &dim.elements[e as usize].name, next.as_deref());
}

/// A label operation applied to a model's meta (a description, "" clearing it; a cube's order, a
/// list of its dimensions' names or null); what it replaced, as a "set" that puts it back.
pub(crate) fn apply_label(meta: &mut crate::meta::Meta, op: &Value) -> Value {
    if is_reorder_op(op) {
        return apply_reorder(meta, op);
    }
    if is_name_label(op) {
        return apply_rename(meta, op);
    }
    let mut was = Map::new();
    for (field, value) in op["set"].as_object().into_iter().flatten() {
        if field == "order" {
            was.insert(field.clone(), apply_order(meta, &op["target"], value));
        } else {
            was.insert(field.clone(), json!(apply_description(meta, &op["target"], value.as_str().unwrap_or_default().to_string())));
        }
    }
    Value::Object(was)
}

/// A cube's order set in a meta: names to positions (null: as stored); the names it had, or null.
fn apply_order(meta: &mut crate::meta::Meta, t: &Value, value: &Value) -> Value {
    let same = |a: &str, b: &Value| normalise(a) == normalise(b.as_str().unwrap_or_default());
    let Some(ci) = meta.cubes.iter().position(|x| same(&x.name, &t["cube"]) && !x.deleted) else { return Value::Null };
    let names: Vec<String> = meta.cubes[ci].dims.iter().map(|&d| meta.dimensions[d].name.clone()).collect();
    let cube = &mut meta.cubes[ci];
    let old = if cube.order.is_empty() { Value::Null } else { json!(cube.order.iter().map(|&p| names[p].clone()).collect::<Vec<_>>()) };
    cube.order = value.as_array().map(|a| a.iter().filter_map(|x| names.iter().position(|n| same(n, x))).collect()).unwrap_or_default();
    if cube.order.len() != names.len() || cube.order.iter().enumerate().all(|(i, &p)| i == p) {
        cube.order.clear();
    }
    old
}

fn apply_description(meta: &mut crate::meta::Meta, t: &Value, text: String) -> String {
    let same = |a: &str, b: &Value| normalise(a) == normalise(b.as_str().unwrap_or_default());
    if let Some(c) = t.get("cube") {
        if let Some(cube) = meta.cubes.iter_mut().find(|x| same(&x.name, c)) {
            return std::mem::replace(&mut cube.description, text);
        }
    } else if let Some(d) = t.get("dimension") {
        let Some(dim) = meta.dimensions.iter_mut().find(|x| same(&x.name, d) && !x.deleted) else { return String::new() };
        if let Some(a) = t.get("attribute") {
            let Some(name) = dim.attributes.iter().find(|x| same(&x.0, a)).map(|x| x.0.clone()) else { return String::new() };
            return if text.is_empty() { dim.attribute_descriptions.remove(&name) } else { dim.attribute_descriptions.insert(name, text) }.unwrap_or_default();
        }
        match t.get("element") {
            Some(e) => {
                if let Some(el) = dim.elements.iter_mut().find(|x| same(&x.name, e)) {
                    return std::mem::replace(&mut el.description, text);
                }
            }
            None => return std::mem::replace(&mut dim.description, text),
        }
    } else {
        return std::mem::replace(&mut meta.description, text);
    }
    String::new()
}

/// Move::new's names, made one to one (Dec 5): two old objects that land on one new object, by
/// name, are a deleted object renamed out of the way in a sandbox ('Copy' to 'Copy (deleted)') and
/// a new one that took its name ('copy'). The base still has the deleted one under its old name,
/// so the one that got there through a rename is it; the other is new and has nowhere to go (the
/// reference's base leaves deleted objects out). Read through the new one, a cube of other
/// dimensions answered the sandbox's reads (a panic in debug builds, a wrong cell in release).
fn one_each(to: Vec<Option<usize>>, renamed: impl Fn(usize) -> bool) -> Vec<Option<usize>> {
    let mut count: std::collections::HashMap<usize, usize> = std::collections::HashMap::new();
    for x in to.iter().flatten() {
        *count.entry(*x).or_default() += 1;
    }
    if count.values().all(|&n| n == 1) {
        return to;
    }
    to.iter().enumerate().map(|(i, x)| match x {
        Some(n) if count[n] > 1 && !renamed(i) => None,
        _ => *x,
    }).collect()
}

/// api.py _area_at: the cells `r` covers where position `pos` is the element `e`, every other
/// position at a leaf its target allows (0 if the element is outside its target or level).
fn area_at(model: &crate::model::Model, ci: usize, r: &crate::model::Rule, pos: usize, e: Option<u32>) -> u64 {
    let Some(e) = e else { return 0 };
    if r.target[pos].as_ref().is_some_and(|b| !b.get(e as usize).copied().unwrap_or(false)) {
        return 0;
    }
    let leaf = model.dim(ci, pos).is_leaf.get(e as usize).copied().unwrap_or(false);
    if (leaf && !r.leaves) || (!leaf && !r.totals) {
        return 0;
    }
    (0..model.ndims(ci)).filter(|&q| q != pos).map(|q| r.fan[q].len() as u64).product()
}

/// api.py _restructure_order: an order step's list, every dimension of the cube once, as the cube
/// names them.
/// api.py _restructure_add: an add step's operation, the sentence the answer says about it, and
/// what it chose. The cells go to `at`, else to where a read that leaves the dimension out looks
/// (its first leaf at weight 1); a flat dimension with no default takes its first element,
/// which becomes its default. Other cubes' rules pin the dimension at the element a read
/// without it looks at when that holds `at` at weight 1, else at `at`.
fn restructure_add<K: Key>(meta: &crate::meta::Meta, cube: &str, own: &[String], shown: &[String], step: &Map<String, Value>) -> Res<(Value, String, Value)> {
    let extra: Vec<&str> = step.keys().map(|k| k.as_str()).filter(|k| !["add", "at", "position"].contains(k)).collect();
    if !extra.is_empty() {
        return Err(api_err(format!("An add step takes add, at and position, not {}.", extra.join(", ")), vec!["add".into(), "at".into(), "position".into()],
                           r#"Write an add step like {"add": "Currency", "at": "AUD"}."#));
    }
    let given = &step["add"];
    let Some(dname_given) = given.as_str().filter(|s| !s.trim().is_empty()) else {
        return Err(api_err(format!("add names a dimension, not {}.", crate::write::py_repr(given)), vec!["add".into()], r#"Write an add step like {"add": "Currency"}."#));
    };
    let live_dims: Vec<String> = meta.dimensions.iter().filter(|d| !d.deleted).map(|d| d.name.clone()).collect();
    let Some(di) = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(dname_given) && !d.deleted) else {
        let near = closest(dname_given, &live_dims, 5);
        return Err(api_err(format!("There is no dimension '{dname_given}'."), if near.is_empty() { live_dims } else { near },
                           "Use one of the model's dimensions; describe_model lists them."));
    };
    let dim = &meta.dimensions[di];
    let dname = dim.name.clone();
    if crate::meta::is_system_name(&dname) {
        return Err(api_err(format!("'{dname}' is an attribute dimension, which niisa builds; it cannot be added to a cube."), vec![], "Add a dimension of the model."));
    }
    if own.iter().any(|n| normalise(n) == normalise(&dname)) {
        return Err(api_err(format!("Cube '{cube}' has '{dname}' already."), own.to_vec(), "Add a dimension the cube does not have."));
    }
    let position = step.get("position").filter(|p| !p.is_null());
    let n = shown.len() + 1;
    let pos = match position {
        None => None,
        Some(p) => match p.as_i64().filter(|&x| !p.is_boolean() && 1 <= x && x as usize <= n) {
            Some(x) => Some(x as usize),
            None => return Err(api_err(format!("position must be a whole number from 1 to {n}, not {}.", crate::write::py_repr(p)), vec!["position".into()],
                                       format!("Leave it out to show '{dname}' last."))),
        },
    };
    let name_of = |e: u32| dim.elements[e as usize].name.clone();
    let is_total = |e: u32| !dim.elements[e as usize].children.is_empty();
    let one = crate::num::Q::new(1, 1);
    let read = crate::api::Api::<K>::default_element_of(dim);
    let weights: Vec<(u32, crate::num::Q)> = read.map(|r| dim.leaves_under(r).to_vec()).unwrap_or_default();
    let at = step.get("at").filter(|a| !a.is_null());
    let mut record = false;
    let (at_name, why) = if let Some(at) = at {
        let found = at.as_str().and_then(|a| {
            let k = normalise(a);
            let mut hits = (0..dim.elements.len() as u32).filter(|&e| normalise(&dim.elements[e as usize].name) == k);
            let first = hits.clone().find(|&e| !dim.elements[e as usize].deleted);
            first.or_else(|| hits.next())
        });
        let Some(e) = found.filter(|&e| !dim.elements[e as usize].deleted) else {
            return Err(api_err(format!("'{}' is not an element of '{dname}'.", as_str(at)), dim.live().into_iter().take(20).map(name_of).collect(),
                               "Give at as a leaf of the dimension."));
        };
        if is_total(e) {
            return Err(api_err(format!("'{}' is a total of '{dname}': the cells need a leaf.", name_of(e)),
                               dim.leaves_under(e).iter().take(20).map(|x| name_of(x.0)).collect(), "Give at as a leaf, such as one of these."));
        }
        (name_of(e), "as given".to_string())
    } else if let Some(r) = read {
        let Some(leaf) = weights.iter().find(|(_, w)| *w == one).map(|x| x.0) else {
            return Err(api_err(format!("No leaf under '{}', the element a read without '{dname}' looks at, adds into it at weight 1.", name_of(r)),
                               dim.live().into_iter().filter(|&e| !is_total(e)).take(20).map(name_of).collect(), "Give at, the leaf the cells go to."));
        };
        let why = if leaf != r {
            format!("the first leaf under '{}', what a read without '{dname}' looks at", name_of(r))
        } else {
            format!("what a read without '{dname}' looks at")
        };
        (name_of(leaf), why)
    } else {
        let live = dim.live();
        let Some(&first) = live.first() else {
            return Err(api_err(format!("'{dname}' has no elements to put the cells on."), vec![], "Add elements to it first (add_elements)."));
        };
        let mut first = first;
        if is_total(first) {
            let Some(leaf) = dim.leaves_under(first).iter().find(|(_, w)| *w == one).map(|x| x.0) else {
                return Err(api_err(format!("'{dname}' has no default and no leaf to choose."), vec![], "Give at, the leaf the cells go to."));
            };
            first = leaf;
        }
        record = dim.default.is_none() && !live.iter().any(|&e| is_total(e));
        let why = format!("the first element of '{dname}'{}", if record { ", now its default, so reads without it find the cells" } else { "" });
        (name_of(first), why)
    };
    let at_id = (0..dim.elements.len() as u32).find(|&e| !dim.elements[e as usize].deleted && normalise(&dim.elements[e as usize].name) == normalise(&at_name));
    let held = read.is_some() && weights.iter().any(|(e, w)| Some(*e) == at_id && *w == one);
    let pin = if held { name_of(read.unwrap()) } else { at_name.clone() };
    let mut order = Value::Null;
    if let Some(p) = pos.filter(|&p| p != n) {
        let mut names: Vec<String> = shown[..p - 1].to_vec();
        names.push(dname.clone());
        names.extend_from_slice(&shown[p - 1..]);
        let mut stored = own.to_vec();
        stored.push(dname.clone());
        if names != stored {
            order = json!(names);
        }
    }
    let op = json!({"op": "add_cube_dimension", "cube": cube, "dimension": dname, "at": at_name, "pin": pin, "order": order, "default": record});
    let mut note = if at.is_none() {
        format!("The cells of '{cube}' go to '{at_name}' of '{dname}' ({why}); give at to choose another leaf.")
    } else {
        format!("The cells of '{cube}' go to '{at_name}' of '{dname}'.")
    };
    if let (Some(_), Some(r), false) = (at, read, held) {
        note.push_str(&format!(" Reads that leave '{dname}' out look at '{}', which does not hold '{at_name}' at weight 1, so they will not see these cells.", name_of(r)));
    }
    let mut info = json!({"dimension": dname, "at": at_name, "chosen": why, "rules_read_it_at": pin});
    if record {
        info["default_recorded"] = json!(at_name);
    }
    Ok((op, note, info))
}

fn restructure_order(cube: &str, own: &[String], order: &Value) -> Res<Vec<String>> {
    let Some(list) = order.as_array().filter(|a| a.iter().all(|x| x.is_string())) else {
        return Err(api_err(format!("order must be a list of the cube's dimensions, not {}.", crate::write::py_repr(order)), own.to_vec(),
                           "Write order as every dimension of the cube once, in the order to show them."));
    };
    let mut out: Vec<String> = Vec::with_capacity(list.len());
    for x in list {
        let x = x.as_str().unwrap();
        let Some(hit) = own.iter().find(|n| normalise(n) == normalise(x)) else {
            return Err(api_err(format!("Cube '{cube}' has no dimension '{x}'."), own.to_vec(), "Use one of the cube's dimensions."));
        };
        if out.contains(hit) {
            return Err(api_err(format!("'{hit}' is in the order twice."), own.to_vec(), "Name each dimension once."));
        }
        out.push(hit.clone());
    }
    if out.len() != own.len() {
        let missing: Vec<String> = own.iter().filter(|n| !out.contains(n)).map(|n| crate::write::py_repr(&json!(n))).collect();
        return Err(api_err(format!("The order leaves out {}.", missing.join(", ")), own.to_vec(), "Name every dimension of the cube once."));
    }
    Ok(out)
}

/// A cube's cells sorted by coordinate, the last of any coordinate given twice kept (as a map
/// built from them in order keeps it).
pub(crate) fn sorted_last(mut cells: Vec<(Vec<u32>, i64)>) -> Vec<(Vec<u32>, i64)> {
    use rayon::slice::ParallelSliceMut;
    cells.par_sort_by(|a, b| a.0.cmp(&b.0)); // stable: the order given stays among equals
    // in place: each coordinate's last over the one before (no second copy of the cells)
    let mut w = 0;
    for r in 0..cells.len() {
        if w > 0 && cells[w - 1].0 == cells[r].0 {
            cells.swap(w - 1, r);
        } else {
            cells.swap(w, r);
            w += 1;
        }
    }
    cells.truncate(w);
    cells
}

/// A stored value as an input's raw number at its cell type's store scale (with_writes').
fn raw_of(v: crate::api::V, t: &crate::model::NType) -> Res<i64> {
    let store = t.store_scale();
    let raw = match v {
        crate::api::V::Fixed(n, s) if s <= store => n * 10i128.pow(store - s),
        other => {
            let d = crate::write::v_dec(other)?;
            crate::num::parse_scaled(&d.plain(), t.scale).map_err(internal_err)? * 10i128.pow(store - t.scale)
        }
    };
    i64::try_from(raw).map_err(internal_err)
}

impl<K: Key> Api<K> {
    /// Dec 8 (api.py _sum_removed): the cells removes with keep sum make, into `extra` (by the
    /// new model's cubes), from the base's cells of each cube and its companion, summed over the
    /// dimension by its weights in the new model. A cell the sandbox wrote keeps its write.
    /// Refused, as the remove step was, when the base now holds cells that cannot be summed.
    fn sum_removed(&self, ops: &[&Value], runtime: &crate::model::Model, meta: &crate::meta::Meta, moved: &crate::api::Ordered<crate::api::Write>,
                   extra: &mut [Vec<(Vec<u32>, i64)>]) -> Res<usize> {
        let base = &self.eng(None).model;
        let mv = Move::new(base, runtime);
        let t = crate::renames::Translate::new(&base.renames, &runtime.renames);
        let mut made = 0;
        for op in ops {
            let name = |k: &str| normalise(op[k].as_str().unwrap_or_default());
            let Some(nc) = runtime.cubes.iter().position(|c| normalise(&c.name) == name("cube")) else { continue };
            let Some(oc) = (0..base.cubes.len()).find(|&c| base.cubes[c].held_of.is_none() && mv.cube_of(c) == Some(nc)) else {
                continue; // a cube the sandbox made: no base cells
            };
            let Some(dm) = meta.dimensions.iter().position(|d| normalise(&d.name) == name("dimension")) else { continue };
            let dim = &meta.dimensions[dm];
            let Some(p) = base.cubes[oc].dims.iter().position(|&d| normalise(&t.dimension(&base.dims[d].name)) == normalise(&dim.name)) else { continue };
            let bd = base.cubes[oc].dims[p];
            let Some(total) = dim.id_of(op["keep"].as_str().unwrap_or_default()) else { continue };
            let back: HashMap<u32, u32> = (0..base.dims[bd].names.len() as u32).filter_map(|e| mv.elem(bd, e).map(|n| (n, e))).collect();
            let weights: HashMap<u32, crate::num::Q> = dim.leaves_under(total).iter().filter_map(|&(l, w)| back.get(&l).map(|&b| (b, w))).collect();
            let round = op["round"] == json!(true);
            for x in std::iter::once(oc).chain((0..base.cubes.len()).filter(|&x| base.cubes[x].held_of == Some(oc))) {
                let Some(nx) = mv.cube_of(x) else { continue };
                let all: Vec<Vec<bool>> = (0..base.ndims(x)).map(|q| vec![true; base.dim(x, q).names.len()]).collect();
                let mut list = self.eng(None).cells_where(None, x, &all).map_err(internal_err)?;
                if !base.cubes[x].rules.is_empty() {
                    list.retain(|(c, _)| base.winning(x, c, true).is_none());
                }
                let label = |c: &[u32], skip: Option<usize>| format!("{}: {}", base.cubes[x].name,
                    c.iter().enumerate().filter(|(q, _)| Some(*q) != skip).map(|(q, &v)| base.dim(x, q).names[v as usize].clone()).collect::<Vec<_>>().join(", "));
                let out = sum_over(base, x, p, &weights, &list, &self.text.cells(None, x), round, &label)?;
                let found: Vec<String> = out.texts.into_iter().chain(out.decimals).collect();
                if !found.is_empty() {
                    let n = found.len();
                    return Err(structure_err(format!("{n} cell{} of cube '{}' in the base cannot be summed over '{}' as the remove in this sandbox does.",
                                                     if n != 1 { "s" } else { "" }, base.cubes[x].name, dim.name),
                                             found.into_iter().take(10).collect(), "Discard this sandbox and remove again (keep a leaf, or round: true)."));
                }
                // the base's other positions, in the new cube's order
                let rest: Vec<usize> = (0..base.ndims(x)).filter(|&q| q != p).collect();
                let at: Option<Vec<usize>> = runtime.cubes[nx].dims.iter().map(|&d| {
                    rest.iter().position(|&q| normalise(&t.dimension(&base.dims[base.cubes[x].dims[q]].name)) == normalise(&runtime.dims[d].name))
                }).collect();
                let Some(at) = at else { continue };
                for (r, raw) in out.sums {
                    let Some(coord) = at.iter().map(|&i| mv.elem(base.cubes[x].dims[rest[i]], r[i])).collect::<Option<Vec<u32>>>() else { continue };
                    let key = (nx, coord);
                    if moved.get(&key).is_some() {
                        continue; // the sandbox's own write there
                    }
                    let to = Self::input_at(runtime, &key);
                    extra[to.0].push((to.1, raw));
                    made += 1;
                }
            }
        }
        Ok(made)
    }
}

/// Dec 8 (restructure_cube remove keep sum; api.py sum_over): what summing cube `x`'s inputs
/// over position `p` makes, each leaf by its weight under the total (`weights`).
pub(crate) struct Summed {
    /// keyed by the coordinate without p, raw at the cell's store scale, in the order first seen
    pub sums: Vec<(Vec<u32>, i64)>,
    pub summed: usize,
    pub outside: usize,
    pub texts: Vec<String>,
    pub decimals: Vec<String>,
}

/// `cells` (numbers, raw at their store scale) and `texts` of cube `x` of `model`, summed over
/// position p; `label` names a cell (its cube and elements). Text cells and sums with more
/// decimals than the cell's type holds (rounded half away from zero when `round`) are listed.
#[allow(clippy::too_many_arguments)]
pub(crate) fn sum_over(model: &crate::model::Model, x: usize, p: usize, weights: &HashMap<u32, crate::num::Q>,
                       cells: &[(Vec<u32>, i64)], texts: &[(Vec<u32>, u32)], round: bool,
                       label: &dyn Fn(&[u32], Option<usize>) -> String) -> Res<Summed> {
    use crate::num::{pow10, Q};
    let overflow = || internal_err("a sum over the removed dimension outgrew 128 bits");
    let mut all: Vec<(&Vec<u32>, Option<i64>, Option<u32>)> = cells.iter().map(|(c, v)| (c, Some(*v), None))
        .chain(texts.iter().map(|(c, t)| (c, None, Some(*t)))).collect();
    all.sort_by(|a, b| a.0.cmp(b.0));
    let mut out = Summed { sums: Vec::new(), summed: 0, outside: 0, texts: Vec::new(), decimals: Vec::new() };
    let mut order: Vec<Vec<u32>> = Vec::new();
    let mut totals: HashMap<Vec<u32>, Q> = HashMap::new();
    for (c, v, t) in all {
        if let Some(t) = t {
            out.texts.push(format!("{} = {}", label(c, None), crate::write::py_repr(&json!(&*crate::text::get(t)))));
            continue;
        }
        let Some(&w) = weights.get(&c[p]) else {
            out.outside += 1;
            continue;
        };
        out.summed += 1;
        let store = model.store_scale(x, c);
        let part = Q::scaled(v.unwrap_or(0) as i128, store).try_mul(w).ok_or_else(overflow)?;
        let mut rest = c.clone();
        rest.remove(p);
        match totals.get_mut(&rest) {
            Some(q) => *q = q.try_add(part).ok_or_else(overflow)?,
            None => {
                totals.insert(rest.clone(), part);
                order.push(rest);
            }
        }
    }
    // any leaf: the removed dimension sets no cell's type (the step refuses a type dimension)
    let first = weights.keys().min().copied().unwrap_or(0);
    for rest in order {
        let total = totals[&rest];
        let mut coord = rest.clone();
        coord.insert(p, first);
        let t = model.cell_type(x, &coord);
        let units = total.n.checked_mul(pow10(t.scale)).ok_or_else(overflow)?;
        let raw = if units % total.d == 0 {
            units / total.d
        } else if round {
            // half away from zero, exactly
            let twice = units.unsigned_abs() * 2 / total.d.unsigned_abs();
            let whole = (twice + 1) / 2;
            if units < 0 { -(whole as i128) } else { whole as i128 }
        } else {
            let shown = total.round_scaled(t.scale + 4);
            out.decimals.push(format!("{} = {}... (fixed({}))", label(&coord, Some(p)), crate::load_data::scaled_text(shown, t.scale + 4), t.scale));
            continue;
        };
        if raw == 0 {
            continue; // a zero is an empty cell (as a written 0 is)
        }
        let raw = raw.checked_mul(pow10(t.store_scale() - t.scale)).ok_or_else(overflow)?;
        out.sums.push((rest, i64::try_from(raw).map_err(|_| overflow())?));
    }
    Ok(out)
}
