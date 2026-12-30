// SPDX-License-Identifier: AGPL-3.0-only
//! load_dimension (stage plan 8b), the twin of niisa_ref/dimload.py: a dimension's elements,
//! parents, weights, types and attribute values from one table, planned as the structure tools
//! that already exist would make them (see dimload.py for the plan's order and rules).

use crate::meta::normalise;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

pub const RESERVED: [&str; 4] = ["element", "parent", "weight", "type"];

#[derive(Default)]
pub struct Table {
    pub elements: Vec<String>,
    pub rows: Vec<String>,
    pub links: Vec<(String, String, String)>,
    pub types: HashMap<String, String>,
    pub attributes: Vec<String>,
    pub values: HashMap<String, Vec<(String, String)>>, // element -> (attribute, value), in column order
}

fn collapse(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// dimload.py read: the table's content, or the problem with its header or a row.
/// Other names for the reserved columns (dimload.py ALIASES), as other tools write them.
fn alias(l: String) -> String {
    match l.as_str() {
        "child" | ":child" | ":element" => "element".into(),
        ":parent" => "parent".into(),
        ":weight" => "weight".into(),
        ":type" | "nodetype" | ":nodetype" => "type".into(),
        _ => l,
    }
}

/// Columns a load leaves out (dimload.py read's ignore): none, every non-reserved one, or these.
pub enum Ignore {
    No,
    All,
    These(Vec<String>),
}

pub fn read(header: &[String], records: &[Vec<String>], ignore: &Ignore) -> Result<Table, String> {
    let keys: Vec<String> = header.iter().map(|h| collapse(h)).collect();
    let low: Vec<String> = keys.iter().map(|k| alias(k.to_lowercase())).collect();
    let others: Vec<&String> = keys.iter().zip(&low).filter(|(_, l)| !RESERVED.contains(&l.as_str())).map(|(k, _)| k).collect();
    let mut skip: HashSet<String> = HashSet::new();
    match ignore {
        Ignore::No => {}
        Ignore::All => skip.extend(others.iter().map(|k| k.to_lowercase())),
        Ignore::These(names) => {
            for n in names {
                let n = collapse(n).to_lowercase();
                if !others.iter().any(|k| k.to_lowercase() == n) {
                    let list: Vec<String> = others.iter().map(|k| k.to_string()).collect();
                    return Err(format!("has no column '{}' to ignore (other columns: {})", names.iter().find(|x| collapse(x).to_lowercase() == n).unwrap(),
                                       if list.is_empty() { "none".to_string() } else { list.join(", ") }));
                }
                skip.insert(n);
            }
        }
    }
    if !low.iter().any(|k| k == "element") {
        return Err(format!("has no 'element' column (its header is: {})", keys.join(", ")));
    }
    let distinct: HashSet<&String> = low.iter().collect();
    if distinct.len() != low.len() {
        return Err("names a column twice".into());
    }
    let at: HashMap<&str, usize> = RESERVED.iter().filter_map(|k| low.iter().position(|l| l == k).map(|i| (*k, i))).collect();
    let attributes = keys.iter().zip(&low).filter(|(k, l)| !RESERVED.contains(&l.as_str()) && !skip.contains(&k.to_lowercase())).map(|(k, _)| k.clone()).collect();
    let mut t = Table { attributes, ..Default::default() };
    let mut seen: HashMap<String, String> = HashMap::new();
    let mut weights: HashMap<(String, String), String> = HashMap::new();
    let mut row_keys: HashSet<String> = HashSet::new();
    for (i, rec) in records.iter().enumerate() {
        let n = i + 2;
        let field = |k: &str| at.get(k).and_then(|&c| rec.get(c)).map(|v| collapse(v)).unwrap_or_default();
        let name = field("element");
        if name.is_empty() {
            if rec.iter().any(|x| !x.trim().is_empty()) {
                return Err(format!("row {n} has no element"));
            }
            continue;
        }
        let mut listed = |s: String, t: &mut Table| -> String {
            let key = normalise(&s);
            if let Some(v) = seen.get(&key) {
                return v.clone();
            }
            seen.insert(key, s.clone());
            t.elements.push(s.clone());
            s
        };
        let name = listed(name, &mut t);
        if row_keys.insert(normalise(&name)) {
            t.rows.push(name.clone());
        }
        let ty = field("type");
        // total and numeric (the dimension export) and C and N: descriptions, not types;
        // S is text (dimload.py NOT_TYPES, TYPE_NAMES)
        let lower = ty.to_lowercase();
        if !ty.is_empty() && !matches!(lower.as_str(), "total" | "numeric" | "c" | "n" | "consolidated") && !t.types.contains_key(&name) {
            t.types.insert(name.clone(), if matches!(lower.as_str(), "s" | "string") { "text".to_string() } else { ty });
        }
        let parent = field("parent");
        if !parent.is_empty() {
            let parent = listed(parent, &mut t);
            if normalise(&parent) == normalise(&name) {
                return Err(format!("row {n} puts '{name}' under itself"));
            }
            let w = field("weight");
            let w = if w.is_empty() { "1".to_string() } else { w };
            let key = (normalise(&name), normalise(&parent));
            match weights.get(&key) {
                Some(old) if *old != w => return Err(format!("row {n} gives '{name}' under '{parent}' weight {w}, an earlier row {old}")),
                Some(_) => {}
                None => {
                    weights.insert(key, w.clone());
                    t.links.push((name.clone(), parent, w));
                }
            }
        }
        for (c, (k, l)) in keys.iter().zip(&low).enumerate() {
            if RESERVED.contains(&l.as_str()) || skip.contains(&k.to_lowercase()) {
                continue;
            }
            let v = rec.get(c).map(|v| collapse(v)).unwrap_or_default();
            if !v.is_empty() {
                let vals = t.values.entry(name.clone()).or_default();
                match vals.iter_mut().find(|(a, _)| a == k) {
                    Some(x) => x.1 = v,
                    None => vals.push((k.clone(), v)),
                }
            }
        }
    }
    if t.elements.is_empty() {
        return Err("has no rows".into());
    }
    Ok(t)
}

fn plain(s: &str) -> bool {
    let s = s.strip_prefix('-').unwrap_or(s);
    let (a, b) = s.split_once('.').map_or((s, None), |(a, b)| (a, Some(b)));
    !a.is_empty() && a.bytes().all(|c| c.is_ascii_digit()) && b.is_none_or(|b| !b.is_empty() && b.bytes().all(|c| c.is_ascii_digit()))
}

/// dimload.py same_value: equal as numbers when both are plain decimals, else as text.
pub fn same_value(a: &str, b: &str) -> bool {
    if plain(a) && plain(b) {
        let norm = |s: &str| {
            let neg = s.starts_with('-');
            let s = s.trim_start_matches('-');
            let (i, f) = s.split_once('.').unwrap_or((s, ""));
            let i = i.trim_start_matches('0');
            let f = f.trim_end_matches('0');
            let zero = i.is_empty() && f.is_empty();
            (neg && !zero, i.to_string(), f.to_string())
        };
        return norm(a) == norm(b);
    }
    a == b
}

/// dimload.py same_weight: the same number ("0.5" and "1/2").
pub fn same_weight(a: &str, b: &str) -> bool {
    match (crate::compile::parse_weight(&json!(a), ""), crate::compile::parse_weight(&json!(b), "")) {
        (Ok(x), Ok(y)) => x.to_json() == y.to_json(),
        _ => a == b,
    }
}

fn weight_value(w: &str) -> Value {
    w.parse::<i64>().map(|i| json!(i)).unwrap_or_else(|_| json!(w))
}

fn prefix(w: &str) -> String {
    match w {
        "1" => String::new(),
        "-1" => "-".into(),
        "0" => "~".into(),
        _ => format!("*{w} "),
    }
}

/// An existing element as plan reads it: name, parents with weight text, type, attribute values.
pub struct Have {
    pub name: String,
    pub parents: Vec<(String, String)>,
    pub ntype: Option<String>,
    pub values: HashMap<String, String>,
}

pub struct Existing {
    pub name: String,
    pub elements: Vec<Have>, // in id order
    pub attributes: Vec<String>,
}

#[derive(Default)]
pub struct Plan {
    pub steps: Vec<(&'static str, Map<String, Value>)>,
    pub not_applied: Vec<String>,
    pub counts: Vec<(&'static str, usize)>,
}

fn obj(v: Value) -> Map<String, Value> {
    v.as_object().cloned().unwrap_or_default()
}

/// Attribute values a write step holds: every step checks the dimension's aliases.
pub const WRITE: usize = 50_000;

/// dimload.py plan.
pub fn plan(t: &Table, dim_name: &str, existing: Option<&Existing>, mv: bool, delete: bool) -> Plan {
    let mut p = Plan::default();
    let mut children: HashMap<String, Vec<(String, String)>> = HashMap::new();
    let mut parents: HashMap<String, Vec<(String, String)>> = HashMap::new();
    for (c, par, w) in &t.links {
        children.entry(normalise(par)).or_default().push((c.clone(), w.clone()));
        parents.entry(normalise(c)).or_default().push((par.clone(), w.clone()));
    }
    let Some(ex) = existing else {
        let mut cons = Map::new();
        for par in &t.elements {
            if let Some(kids) = children.get(&normalise(par)) {
                cons.insert(par.clone(), Value::Array(kids.iter().map(|(c, w)| if w == "1" { json!(c) } else { json!([c, weight_value(w)]) }).collect()));
            }
        }
        let mut elements = Map::new();
        for e in &t.elements {
            let mut meta = Map::new();
            if let Some(ty) = t.types.get(e) {
                meta.insert("type".into(), json!(ty));
            }
            elements.insert(e.clone(), Value::Object(meta));
        }
        let mut definition = Map::new();
        definition.insert("name".into(), json!(dim_name));
        if !cons.is_empty() {
            definition.insert("consolidations".into(), Value::Object(cons));
        }
        if !t.attributes.is_empty() {
            definition.insert("attributes".into(), Value::Object(t.attributes.iter().map(|a| (a.clone(), json!({"kind": "text"}))).collect()));
        }
        definition.insert("elements".into(), Value::Object(elements));
        p.steps.push(("add_dimension", obj(json!({"dimension": Value::Object(definition)}))));
        // Attribute values as writes to its attribute cube (dimload.py): inputs like any other, logged and revertible.
        let cells: Vec<Value> = t.elements.iter().flat_map(|e| t.values.get(e).into_iter().flat_map(move |vals| {
            vals.iter().map(move |(a, v)| json!({"cell": {dim_name: e, format!("#_{dim_name}_"): a}, "value": v}))
        })).collect();
        for chunk in cells.chunks(WRITE) {
            p.steps.push(("write_cells", obj(json!({"cube": format!("#_{dim_name}"), "cells": chunk}))));
        }
        p.counts = vec![("elements_added", t.elements.len()), ("attribute_values", cells.len())];
        return p;
    };
    let idx: HashMap<String, usize> = ex.elements.iter().enumerate().map(|(i, h)| (normalise(&h.name), i)).collect();
    let get = |n: &str| &ex.elements[idx[&normalise(n)]];
    let is_new = |n: &str| !idx.contains_key(&normalise(n));
    let name = |n: &str| if is_new(n) { n.to_string() } else { get(n).name.clone() };
    for a in &t.attributes {
        if !ex.attributes.iter().any(|x| normalise(x) == normalise(a)) {
            p.steps.push(("add_attribute", obj(json!({"dimension": ex.name, "name": a, "kind": "text"}))));
        }
    }
    let mut emitted: HashSet<String> = HashSet::new();
    fn outline(e: &str, depth: usize, w: &str, emitted: &mut HashSet<String>, children: &HashMap<String, Vec<(String, String)>>,
               is_new: &dyn Fn(&str) -> bool, name: &dyn Fn(&str) -> String) -> Vec<String> {
        let line = format!("{}{}{}", "  ".repeat(depth), prefix(w), name(e));
        if !is_new(e) || emitted.contains(&normalise(e)) {
            return vec![line];
        }
        emitted.insert(normalise(e));
        let mut out = vec![line];
        for (c, cw) in children.get(&normalise(e)).cloned().unwrap_or_default() {
            if is_new(&c) {
                out.extend(outline(&c, depth + 1, &cw, emitted, children, is_new, name));
            }
        }
        out
    }
    let types_meta = |lines: &[String]| -> Option<Value> {
        let mut m = Map::new();
        for l in lines {
            let n = crate::structure::outline_name(l);
            if let Some(ty) = t.types.get(&n).filter(|_| !idx.contains_key(&normalise(&n))) {
                m.insert(n, json!({"type": ty}));
            }
        }
        (!m.is_empty()).then_some(Value::Object(m))
    };
    let new: Vec<String> = t.elements.iter().filter(|e| is_new(e)).cloned().collect();
    // Under existing parents: one step for each parent, as every step rebuilds the structure. The
    // groups come first, so that an element with two parents is spelled out in the step that adds it.
    let mut under: Vec<(String, Vec<(&String, String)>)> = Vec::new();
    let mut at: HashMap<String, usize> = HashMap::new();
    for e in &new {
        for (par, w) in parents.get(&normalise(e)).into_iter().flatten() {
            if !is_new(par) {
                let par = name(par);
                let i = *at.entry(par.clone()).or_insert_with(|| {
                    under.push((par, Vec::new()));
                    under.len() - 1
                });
                under[i].1.push((e, w.clone()));
            }
        }
    }
    for (par, kids) in under {
        let mut lines = Vec::new();
        for (e, w) in kids {
            lines.extend(outline(e, 0, &w, &mut emitted, &children, &is_new, &name));
        }
        let mut args = obj(json!({"dimension": ex.name, "under": par, "elements": lines}));
        if let Some(m) = types_meta(&lines) {
            args.insert("metadata".into(), m);
        }
        p.steps.push(("add_elements", args));
    }
    // Standalone leaves next to each other in the table: one step.
    let mut single: Vec<String> = Vec::new();
    let add_single = |single: &mut Vec<String>, p: &mut Plan| {
        if !single.is_empty() {
            let lines = std::mem::take(single);
            let mut args = obj(json!({"dimension": ex.name, "elements": lines}));
            if let Some(m) = types_meta(&lines) {
                args.insert("metadata".into(), m);
            }
            p.steps.push(("add_elements", args));
        }
    };
    for e in &new {
        if parents.get(&normalise(e)).is_some_and(|v| !v.is_empty()) || emitted.contains(&normalise(e)) {
            continue;
        }
        let kids = children.get(&normalise(e)).cloned().unwrap_or_default();
        let (lines, mut args) = if !kids.is_empty() {
            add_single(&mut single, &mut p);
            let mut lines = outline(e, 0, "1", &mut emitted, &children, &is_new, &name);
            for (c, w) in &kids {
                if !is_new(c) {
                    lines.push(format!("  {}{}", prefix(w), name(c)));
                }
            }
            (lines.clone(), obj(json!({"dimension": ex.name, "hierarchy": e, "elements": lines})))
        } else {
            emitted.insert(normalise(e));
            single.push(e.clone());
            continue;
        };
        if let Some(m) = types_meta(&lines) {
            args.insert("metadata".into(), m);
        }
        p.steps.push(("add_elements", args));
    }
    add_single(&mut single, &mut p);
    let added = new.len();
    let (mut moved, mut reweighted) = (0usize, 0usize);
    for e in &t.rows {
        if is_new(e) || !parents.contains_key(&normalise(e)) {
            continue; // rows without a parent leave an existing element where it is
        }
        let want: Vec<(String, String)> = parents[&normalise(e)].iter().map(|(par, w)| (name(par), w.clone())).collect();
        let cur = get(e).parents.clone();
        let tops: Vec<(String, String)> = want.iter().filter(|(par, _)| is_new(par) && parents.get(&normalise(par)).is_none_or(|v| v.is_empty())).cloned().collect();
        let adds: Vec<(String, String)> = want.iter().filter(|(par, _)| !cur.iter().any(|(c, _)| normalise(par) == normalise(c))).cloned().collect();
        if !mv {
            let rest: Vec<&(String, String)> = adds.iter().filter(|x| !tops.contains(x)).collect();
            let gone = cur.iter().any(|(c, _)| !want.iter().any(|(par, _)| normalise(c) == normalise(par)));
            let changed = want.iter().any(|(par, w)| cur.iter().any(|(c, cw)| normalise(par) == normalise(c) && !same_weight(cw, w)));
            if !rest.is_empty() || gone || changed {
                let curs: Vec<&str> = cur.iter().map(|(c, _)| c.as_str()).collect();
                let wants: Vec<&str> = want.iter().map(|(c, _)| c.as_str()).collect();
                p.not_applied.push(format!("'{}': parents {} in the dimension, {} in the table (pass move: true to apply)", name(e),
                                           if curs.is_empty() { "none".into() } else { curs.join(", ") },
                                           if wants.is_empty() { "none".into() } else { wants.join(", ") }));
            }
            continue;
        }
        let mut adds: Vec<(String, String)> = adds.into_iter().filter(|x| !tops.contains(x)).collect();
        let mut removes: Vec<String> = cur.iter().filter(|(c, _)| !want.iter().any(|(par, _)| normalise(c) == normalise(par))).map(|(c, _)| c.clone()).collect();
        if adds.len() == 1 && removes.len() == 1 {
            p.steps.push(("move_element", obj(json!({"dimension": ex.name, "element": name(e), "from": removes[0], "to": adds[0].0, "weight": weight_value(&adds[0].1)}))));
            moved += 1;
            adds.clear();
            removes.clear();
        }
        for (par, w) in &adds {
            p.steps.push(("move_element", obj(json!({"dimension": ex.name, "element": name(e), "to": par, "weight": weight_value(w)}))));
            moved += 1;
        }
        for par in &removes {
            p.steps.push(("move_element", obj(json!({"dimension": ex.name, "element": name(e), "from": par}))));
            moved += 1;
        }
        for (par, w) in &want {
            if let Some((_, old)) = cur.iter().find(|(c, _)| normalise(c) == normalise(par)) {
                if !same_weight(old, w) {
                    p.steps.push(("move_element", obj(json!({"dimension": ex.name, "element": name(e), "from": par, "to": par, "weight": weight_value(w)}))));
                    reweighted += 1;
                }
            }
        }
    }
    for e in &t.rows {
        if !is_new(e) {
            if let Some(ty) = t.types.get(e) {
                let old = get(e).ntype.clone().unwrap_or_default();
                if old != *ty {
                    p.not_applied.push(format!("'{}': type {} in the dimension, {ty} in the table (changing an element's type comes later)", name(e),
                                               if old.is_empty() { "none" } else { &old }));
                }
            }
        }
    }
    let mut deleted = 0;
    if delete {
        let listed: HashSet<String> = t.elements.iter().map(|e| normalise(e)).collect();
        for h in &ex.elements {
            if !listed.contains(&normalise(&h.name)) {
                p.steps.push(("delete_element", obj(json!({"dimension": ex.name, "element": h.name}))));
                deleted += 1;
            }
        }
    }
    let mut cells = Vec::new();
    for e in &t.elements {
        for (a, v) in t.values.get(e).cloned().unwrap_or_default() {
            let old = if is_new(e) { None } else { get(e).values.get(&a).cloned() };
            let attr = ex.attributes.iter().find(|x| normalise(x) == normalise(&a)).cloned().unwrap_or(a.clone());
            if old.as_deref().is_none_or(|o| !same_value(o, &v)) {
                let mut cell = Map::new();
                cell.insert(ex.name.clone(), json!(name(e)));
                cell.insert(format!("#_{}_", ex.name), json!(attr));
                cells.push(json!({"cell": cell, "value": v}));
            }
        }
    }
    for chunk in cells.chunks(WRITE) {
        p.steps.push(("write_cells", obj(json!({"cube": format!("#_{}", ex.name), "cells": chunk}))));
    }
    p.counts = vec![("elements_added", added), ("moved", moved), ("reweighted", reweighted), ("deleted", deleted), ("attribute_values", cells.len())];
    p
}

impl<K: crate::key::Key> crate::api::Api<K> {
    /// api.py load_dimension (8b).
    pub fn load_dimension(&mut self, args: &Map<String, Value>) -> crate::api::Res<Value> {
        use crate::api::api_err;
        let arg = |k: &str| args.get(k).filter(|v| !v.is_null());
        let truthy = |k: &str| arg(k).is_some_and(|v| v.as_bool() == Some(true));
        let Some(dimension) = arg("dimension").and_then(|d| d.as_str()).filter(|d| !d.trim().is_empty()).map(String::from) else {
            return Err(api_err("load_dimension needs the dimension's name.", vec!["dimension".into()], "Name the dimension to load (a new name creates it)."));
        };
        let (file, rows) = (arg("file"), arg("rows"));
        if file.is_some() == rows.is_some() {
            return Err(api_err("Give file (a name in the import folder) or rows, not both.", vec!["file".into(), "rows".into()],
                               r#"Pass file: "accounts.csv", or rows: [{"element": "6001", "parent": "6000", "Description": "Wages"}, ...]."#));
        }
        let sandbox = arg("sandbox").and_then(|s| s.as_str()).filter(|s| !s.is_empty()).map(String::from);
        let dry_run = truthy("dry_run");
        if dry_run && sandbox.is_some() {
            return Err(api_err("dry_run works in a sandbox of its own; leave sandbox out.", vec!["dry_run".into(), "sandbox".into()], "Leave sandbox out to see what the load would do."));
        }
        let op_id = arg("op_id").map(crate::write::op_key);
        if let Some(prev) = op_id.as_ref().and_then(|k| self.direct_ops.get(k)) {
            let mut r = prev.clone();
            r["replayed"] = json!(true);
            return Ok(r);
        }
        if let Some(sid) = &sandbox {
            self.sandbox(sid)?;
        }
        let (header, records, place) = if let Some(rows) = rows {
            let Some(list) = rows.as_array().filter(|a| a.iter().all(|r| r.is_object())) else {
                return Err(api_err("rows must be a list of objects, one per row.", vec!["rows".into()], r#"Write rows like [{"element": "6001", "parent": "6000"}]."#));
            };
            let mut header: Vec<String> = Vec::new();
            for r in list {
                for k in r.as_object().unwrap().keys() {
                    if !header.contains(k) {
                        header.push(k.clone());
                    }
                }
            }
            let records: Vec<Vec<String>> = list.iter().map(|r| header.iter().map(|h| match r.get(h) {
                None | Some(Value::Null) => String::new(),
                Some(v) => crate::compile::py_str_pub(v),
            }).collect()).collect();
            (header, records, "The rows")
        } else {
            let mut header: Vec<String> = Vec::new();
            let mut records = Vec::new();
            for (fname, path) in self.import_files(file)? {
                let (h, r) = crate::load::read_table(&path).map_err(|_| crate::write::data_err_with(format!("File '{fname}' could not be read."), vec![],
                                                                                                    "Save it as UTF-8 CSV (or Parquet) with a header row."))?;
                if !header.is_empty() && h.iter().map(|x| x.to_lowercase()).ne(header.iter().map(|x| x.to_lowercase())) {
                    return Err(crate::write::data_err_with(format!("File '{fname}' has other columns than the first file."), header.clone(), "Give every file the same header."));
                }
                if header.is_empty() {
                    header = h;
                }
                records.extend(r);
            }
            (header, records, if file.is_some_and(|f| f.is_string()) { "The file" } else { "The files" })
        };
        let ignore = match args.get("ignore_columns").filter(|v| !v.is_null()) {
            None | Some(Value::Bool(false)) => Ignore::No,
            Some(Value::Bool(true)) => Ignore::All,
            Some(Value::Array(a)) if a.iter().all(|x| x.is_string()) => Ignore::These(a.iter().map(|x| x.as_str().unwrap().to_string()).collect()),
            Some(other) => return Err(crate::api::api_err(format!("ignore_columns must be true or a list of column names, not {}.", crate::write::py_repr(other)),
                                                          vec!["ignore_columns".into()], r#"Pass ignore_columns: true to load no attribute columns, or a list such as ["Notes", "Source"]."#)),
        };
        let t = read(&header, &records, &ignore).map_err(|e| crate::write::data_err_with(format!("{place} {e}."), RESERVED.iter().map(|s| s.to_string()).collect(),
            "Give a column 'element' (or 'child'), and optionally 'parent', 'weight' and 'type'; other columns are attributes unless ignore_columns leaves them out."))?;
        let name = collapse(&dimension);
        if let Some(sid) = &sandbox {
            self.enter(sid);
        }
        let found = self.meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(&name) && !d.deleted);
        let existing = found.map(|di| self.dimension_now(di, sandbox.as_deref()));
        self.leave();
        let existing = existing.transpose()?;
        if let Some(ex) = &existing {
            if ex.name.starts_with("#_") {
                return Err(api_err(format!("Dimension '{}' is generated; load the dimension it belongs to.", ex.name), vec![], "Name a model dimension."));
            }
        }
        let p = plan(&t, existing.as_ref().map_or(name.as_str(), |e| e.name.as_str()), existing.as_ref(), truthy("move"), truthy("delete"));
        let own = sandbox.is_none();
        let sid = match &sandbox {
            Some(s) => s.clone(),
            None => {
                let mut a = Map::new();
                a.insert("name".into(), json!(format!("load_dimension {name}")));
                self.create_sandbox(&a)?["sandbox"].as_str().unwrap_or_default().to_string()
            }
        };
        let steps = p.steps.len();
        let mut all = p.steps.into_iter().peekable();
        while let Some((tool, mut a)) = all.next() {
            // Many adds, one per parent: one rebuild for them all (api.py load_dimension, _add_many).
            if tool == "add_elements" && all.peek().is_some_and(|s| s.0 == "add_elements") {
                let mut run = vec![a.clone()];
                while all.peek().is_some_and(|s| s.0 == "add_elements") {
                    run.push(all.next().unwrap().1);
                }
                if run.len() >= crate::structure::LOAD_RUN {
                    if let Err(e) = self.add_many(&sid, &run) {
                        if own {
                            let _ = self.discard_sandbox(&json!(sid));
                        }
                        return Err(e);
                    }
                    continue;
                }
                // a short run: one by one, as before
                for mut m in run {
                    m.insert("sandbox".into(), json!(sid));
                    self.enter(&sid);
                    let done = self.add_elements(&m);
                    self.leave();
                    if let Err(e) = done {
                        if own {
                            let _ = self.discard_sandbox(&json!(sid));
                        }
                        return Err(e);
                    }
                }
                continue;
            }
            // New attributes: one rebuild for them all (each was a rebuild of the model).
            if tool == "add_attribute" && all.peek().is_some_and(|s| s.0 == "add_attribute") {
                let mut run = vec![a.clone()];
                while all.peek().is_some_and(|s| s.0 == "add_attribute") {
                    run.push(all.next().unwrap().1);
                }
                if let Err(e) = self.add_attributes_many(&sid, &run) {
                    if own {
                        let _ = self.discard_sandbox(&json!(sid));
                    }
                    return Err(e);
                }
                continue;
            }
            // Many moves: one rebuild for them all (api.py load_dimension, _move_many).
            if tool == "move_element" {
                let mut run = vec![a.clone()];
                let mut rest = Vec::new();
                while all.peek().is_some_and(|s| s.0 == "move_element") {
                    rest.push(all.next().unwrap().1);
                }
                run.extend(rest);
                if run.len() >= crate::structure::LOAD_RUN {
                    if let Err(e) = self.move_many(&sid, &run) {
                        if own {
                            let _ = self.discard_sandbox(&json!(sid));
                        }
                        return Err(e);
                    }
                    continue;
                }
                // a short run: one by one, as before
                for mut m in run {
                    m.insert("sandbox".into(), json!(sid));
                    let done = self.move_element(&m);
                    self.leave();
                    if let Err(e) = done {
                        if own {
                            let _ = self.discard_sandbox(&json!(sid));
                        }
                        return Err(e);
                    }
                }
                continue;
            }
            a.insert("sandbox".into(), json!(sid));
            // As the server calls each tool: those that read a sandbox see its own model (server.rs READS_IN_SANDBOX).
            if crate::server::READS_IN_SANDBOX.contains(&tool) {
                self.enter(&sid);
            }
            let done = match tool {
                "add_dimension" => self.add_dimension(&a),
                "add_attribute" => self.add_attribute(&a),
                "add_elements" => self.add_elements(&a),
                "move_element" => self.move_element(&a),
                "delete_element" => self.delete_element(&a),
                _ => {
                    self.loading = true;
                    let r = self.write_cells(&a);
                    self.loading = false;
                    r
                }
            };
            self.leave();
            if let Err(e) = done {
                if own {
                    let _ = self.discard_sandbox(&json!(sid));
                }
                return Err(e);
            }
        }
        let mut result = Map::new();
        result.insert("dimension".into(), json!(existing.as_ref().map_or(name.clone(), |e| e.name.clone())));
        result.insert("created".into(), json!(existing.is_none()));
        for (k, v) in &p.counts {
            result.insert(k.to_string(), json!(v));
        }
        result.insert("steps".into(), json!(steps));
        if !p.not_applied.is_empty() {
            result.insert("not_applied".into(), json!(p.not_applied.iter().take(50).collect::<Vec<_>>()));
            if p.not_applied.len() > 50 {
                result.insert("not_applied_count".into(), json!(p.not_applied.len()));
            }
        }
        if dry_run {
            self.discard_sandbox(&json!(sid))?;
            result.insert("dry_run".into(), json!(true));
        } else if own {
            let v = self.commit_sandbox(&json!(sid))?;
            result.insert("version".into(), v["version"].clone());
        } else {
            result.insert("sandbox".into(), json!(sid));
        }
        let result = Value::Object(result);
        if let Some(k) = op_id.filter(|_| !dry_run) {
            self.direct_ops.insert(k, result.clone());
        }
        Ok(result)
    }

    /// api.py _dimension_now: a dimension's live elements as plan reads them (as the sandbox sees it).
    fn dimension_now(&self, di: usize, sandbox: Option<&str>) -> crate::api::Res<Existing> {
        let d = &self.meta.dimensions[di];
        let overlay = match sandbox {
            Some(s) => Some(self.sandboxes.iter().find(|x| x.id == s).map(|x| x.overlay).unwrap_or_default()),
            None => None,
        };
        let mut values: HashMap<u32, HashMap<String, String>> = HashMap::new();
        if let Some(c) = self.meta.cubes.iter().position(|c| c.kind == "attribute" && c.dims.first() == Some(&di)) {
            let adim = &self.meta.dimensions[self.meta.cubes[c].dims[1]];
            let mut keys: Vec<Vec<u32>> = self.input_cells(overlay)?.get(c).map(|l| l.iter().map(|(k, _)| k.clone()).collect()).unwrap_or_default();
            keys.extend(self.text.cells(overlay, c).into_iter().map(|(k, _)| k));
            for k in keys {
                let v = crate::api::out(self.value(overlay, c, &k));
                if let Some(text) = v.as_str().map(String::from).or_else(|| (!v.is_null()).then(|| v.to_string())) {
                    values.entry(k[0]).or_default().insert(adim.elements[k[1] as usize].name.clone(), text);
                }
            }
        }
        let wtext = |w: crate::num::Q| match crate::meta::weight_json(w) {
            Value::String(s) => s,
            other => other.to_string(),
        };
        let elements = d.live().into_iter().map(|e| {
            let el = &d.elements[e as usize];
            Have { name: el.name.clone(), parents: el.parents.iter().map(|&(p, w)| (d.elements[p as usize].name.clone(), wtext(w))).collect(),
                   ntype: el.ntype.clone(), values: values.remove(&e).unwrap_or_default() }
        }).collect();
        Ok(Existing { name: d.name.clone(), elements, attributes: d.attributes.iter().map(|a| a.0.clone()).collect() })
    }
}
