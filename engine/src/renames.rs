// SPDX-License-Identifier: AGPL-3.0-only
//! Renames (stage plan 8b.1; niisa_ref/renames.py): names before and after a list of rename
//! operations, `{"op": "rename", "kind": "element" | "dimension" | "cube" | "attribute",
//! "dimension"?, "from", "to"}`, where "dimension" names the dimension as it was at that step.
//!
//! A rename keeps the id of what it renames: the ledger takes the new name at the same id, and
//! cells move between an old and a new structure by translating names through the renames.
//! Generated names follow their source: dimension D's attribute cube #_D and attribute dimension
//! #_D_, an attribute as an element of #_D_, and cube C's #_input_C.

use crate::meta::normalise;
use serde_json::{json, Map, Value};

const INPUT: &str = "#_input_";

#[derive(Clone, Debug, Default)]
pub struct Renames {
    /// (kind, dimension, from, to), in order.
    pub steps: Vec<(String, Option<String>, String, String)>,
}

fn same(a: &str, b: &str) -> bool {
    normalise(a) == normalise(b)
}

/// The dimension whose attributes `name` holds, for an attribute dimension #_D_.
pub fn attribute_dimension(name: &str) -> Option<&str> {
    if name.starts_with("#_") && name.ends_with('_') && name.len() > 3 {
        Some(&name[2..name.len() - 1])
    } else {
        None
    }
}

fn s(v: &Value) -> String {
    v.as_str().unwrap_or_default().to_string()
}

/// Dec 10: whether a rule's text can name what a rename renames: the rewrite (compile::rename_rule)
/// edits only text that reads as the old name (normalised alike), so a text whose normalised form
/// does not contain the old name's is left as it is, and the model need not be parsed for it (1.5
/// s at full size, on every rename and every replay of one). NIISA_CHECK_RENAME_FILTER=1 makes
/// callers rewrite every rule and compare.
pub fn may_name(text: &str, op: &Value) -> bool {
    let old = normalise(op["from"].as_str().unwrap_or_default());
    old.is_empty() || normalise(text).contains(&old)
}

pub fn check_rename_filter() -> bool {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *ON.get_or_init(|| std::env::var("NIISA_CHECK_RENAME_FILTER").is_ok_and(|v| v == "1"))
}

impl Renames {
    pub fn of(ops: &[Value]) -> Renames {
        Renames {
            steps: ops.iter().filter(|op| op["op"] == "rename")
                .map(|op| (s(&op["kind"]), op["dimension"].as_str().map(String::from), s(&op["from"]), s(&op["to"]))).collect(),
        }
    }

    pub fn is_empty(&self) -> bool {
        self.steps.is_empty()
    }

    pub fn then(&self, other: &Renames) -> Renames {
        Renames { steps: self.steps.iter().chain(other.steps.iter()).cloned().collect() }
    }

    fn order(&self, back: bool) -> Vec<(String, Option<String>, String, String)> {
        if back {
            self.steps.iter().rev().map(|(k, d, a, b)| (k.clone(), d.clone(), b.clone(), a.clone())).collect()
        } else {
            self.steps.clone()
        }
    }

    pub fn dimension(&self, name: &str, back: bool) -> String {
        if let Some(inner) = attribute_dimension(name) {
            return format!("#_{}_", self.dimension(inner, back));
        }
        let mut name = name.to_string();
        for (kind, _, a, b) in self.order(back) {
            if kind == "dimension" && same(&name, &a) {
                name = b;
            }
        }
        name
    }

    pub fn cube(&self, name: &str, back: bool) -> String {
        if let Some(rest) = name.strip_prefix(INPUT) {
            return format!("{INPUT}{}", self.cube(rest, back));
        }
        if let Some(rest) = name.strip_prefix("#_") {
            return format!("#_{}", self.dimension(rest, back)); // an attribute cube #_D
        }
        let mut name = name.to_string();
        for (kind, _, a, b) in self.order(back) {
            if kind == "cube" && same(&name, &a) {
                name = b;
            }
        }
        name
    }

    /// An element of dimension `dim` (named as before these renames, or after them when back).
    pub fn element(&self, dim: &str, name: &str, back: bool) -> String {
        let owner = attribute_dimension(dim);
        let want = if owner.is_some() { "attribute" } else { "element" };
        let mut d = owner.unwrap_or(dim).to_string();
        let mut name = name.to_string();
        for (kind, sd, a, b) in self.order(back) {
            if kind == "dimension" && same(&d, &a) {
                d = b;
            } else if kind == want && sd.as_deref().is_some_and(|x| same(x, &d)) && same(&name, &a) {
                name = b;
            }
        }
        name
    }

    /// A ledger (names in id order) with the names these renames give.
    pub fn ledger(&self, ledger: &Value) -> Value {
        if self.steps.is_empty() {
            return ledger.clone();
        }
        let dims: Vec<Value> = ledger["dimensions"].as_array().map(|v| v.iter().map(|d| {
            let dn = s(&d["name"]);
            let els: Vec<Value> = d["elements"].as_array().map(|e| e.iter().map(|x| json!(self.element(&dn, &s(x), false))).collect()).unwrap_or_default();
            json!({"name": self.dimension(&dn, false), "elements": els})
        }).collect()).unwrap_or_default();
        let cubes: Vec<Value> = ledger["cubes"].as_array().map(|v| v.iter().map(|c| json!(self.cube(&s(c), false))).collect()).unwrap_or_default();
        json!({"dimensions": dims, "cubes": cubes})
    }
}

/// Names in model `old` as model `new` has them: back through old's renames, forward through
/// new's (both count from the same first structure).
pub struct Translate {
    old: Renames,
    new: Renames,
}

impl Translate {
    /// The renames both share (the history before the two models parted) cancel out: only the
    /// ones after are followed. Following them too sent a cube made later under a renamed cube's
    /// old name to the renamed cube (Dec 4: "Trip Plan" renamed "Trip Plan Old", a new "Trip
    /// Plan" made, then any structure change panicked moving its cells into the old cube).
    pub fn new(old: &Renames, new: &Renames) -> Translate {
        let k = old.steps.iter().zip(new.steps.iter()).take_while(|(a, b)| a == b).count();
        Translate { old: Renames { steps: old.steps[k..].to_vec() }, new: Renames { steps: new.steps[k..].to_vec() } }
    }

    pub fn none(&self) -> bool {
        self.old.is_empty() && self.new.is_empty()
    }

    /// Dec 25: no element or attribute is renamed either way, so `element` gives every name back.
    pub fn keeps_element_names(&self) -> bool {
        self.old.steps.iter().chain(&self.new.steps).all(|s| s.0 != "element" && s.0 != "attribute")
    }

    pub fn dimension(&self, name: &str) -> String {
        if self.none() { name.to_string() } else { self.new.dimension(&self.old.dimension(name, true), false) }
    }

    pub fn cube(&self, name: &str) -> String {
        if self.none() { name.to_string() } else { self.new.cube(&self.old.cube(name, true), false) }
    }

    pub fn element(&self, dim: &str, name: &str) -> String {
        if self.none() {
            return name.to_string();
        }
        let first = self.old.dimension(dim, true);
        self.new.element(&first, &self.old.element(dim, name, true), false)
    }
}

// ----- the model document after a rename (everything but rule texts) ---------------------------

fn renamed_key(m: &Map<String, Value>, old: &str, new: &str) -> Map<String, Value> {
    m.iter().map(|(k, v)| (if same(k, old) { new.to_string() } else { k.clone() }, v.clone())).collect()
}

fn is_name(v: &Value, old: &str) -> bool {
    v.as_str().is_some_and(|x| same(x, old))
}

fn outline_line(line: &str, old: &str, new: &str) -> String {
    let name = crate::structure::outline_name(line);
    if !same(&name, old) {
        return line.to_string();
    }
    let text = line.trim_end();
    format!("{}{new}", &text[..text.len() - name.len()])
}

fn cell_keys(cell: &Value, op: &Value) -> Value {
    let Some(m) = cell.as_object() else { return cell.clone() };
    let (kind, old, new) = (s(&op["kind"]), s(&op["from"]), s(&op["to"]));
    match kind.as_str() {
        "dimension" => Value::Object(renamed_key(m, &old, &new)),
        "element" => Value::Object(m.iter().map(|(k, v)| {
            let hit = same(k, &s(&op["dimension"])) && is_name(v, &old);
            (k.clone(), if hit { json!(new) } else { v.clone() })
        }).collect()),
        _ => cell.clone(),
    }
}

pub(crate) fn subset(spec: &Value, dim_name: &str, op: &Value) -> Value {
    let Some(obj) = spec.as_object() else { return spec.clone() };
    let (kind, old, new) = (s(&op["kind"]), s(&op["from"]), s(&op["to"]));
    let mut out = obj.clone();
    let own_element = kind == "element" && same(&s(&op["dimension"]), dim_name);
    let own_attribute = kind == "attribute" && same(&s(&op["dimension"]), dim_name);
    if let Some(h) = out.get("hierarchy").and_then(|h| h.as_object()).filter(|_| own_element) {
        let h: Map<String, Value> = h.iter().map(|(k, v)| {
            (k.clone(), if (k == "below" || k == "above") && is_name(v, &old) { json!(new) } else { v.clone() })
        }).collect();
        out.insert("hierarchy".into(), Value::Object(h));
    }
    if let Some(t) = out.get("text").and_then(|t| t.as_object()).filter(|_| own_attribute) {
        if t.get("on").is_some_and(|on| is_name(on, &old)) {  // a text subset on names has no "on" (Map indexing panics)
            let mut t = t.clone();
            t.insert("on".into(), json!(new));
            out.insert("text".into(), Value::Object(t));
        }
    }
    if let Some(w) = out.get("where").and_then(|w| w.as_object()).filter(|_| own_attribute) {
        let w = renamed_key(w, &old, &new);
        out.insert("where".into(), Value::Object(w));
    }
    for stage in ["data", "sort"] {
        let Some(st) = out.get(stage).and_then(|x| x.as_object()) else { continue };
        let mut st = st.clone();
        if kind == "cube" && is_name(&st.get("cube").cloned().unwrap_or(Value::Null), &old) {
            st.insert("cube".into(), json!(new));
        }
        if let Some(cell) = st.get("cell").cloned() {
            st.insert("cell".into(), cell_keys(&cell, op));
        }
        if stage == "sort" && own_attribute && is_name(&st.get("attribute").cloned().unwrap_or(Value::Null), &old) {
            st.insert("attribute".into(), json!(new));
        }
        out.insert(stage.into(), Value::Object(st));
    }
    if let Some(p) = out.get("picklist").and_then(|p| p.as_object()).filter(|_| own_element) {
        if let Some(els) = p.get("elements").and_then(|e| e.as_array()) {
            let mut p = p.clone();
            p.insert("elements".into(), Value::Array(els.iter().map(|e| if is_name(e, &old) { json!(new) } else { e.clone() }).collect()));
            out.insert("picklist".into(), Value::Object(p));
        }
    }
    Value::Object(out)
}

/// Apply a rename to a model document, in place: the thing renamed and every place that names
/// it, except rule texts (compile::rename_rule) and other models' links (renames.py
/// rename_document).
pub fn rename_document(doc: &mut Value, op: &Value) {
    let (kind, old, new) = (s(&op["kind"]), s(&op["from"]), s(&op["to"]));
    let rename_list = |v: &mut Value| {
        if let Some(a) = v.as_array_mut() {
            for x in a.iter_mut() {
                if is_name(x, &old) {
                    *x = json!(new);
                }
            }
        }
    };
    match kind.as_str() {
        "dimension" => {
            if let Some(dims) = doc["dimensions"].as_array_mut() {
                for d in dims.iter_mut().filter(|d| is_name(&d["name"], &old)) {
                    d["name"] = json!(new);
                }
            }
            if let Some(cubes) = doc["cubes"].as_array_mut() {
                for c in cubes.iter_mut() {
                    rename_list(&mut c["dimensions"]);
                    if c.get("type_dimensions").is_some() {
                        rename_list(&mut c["type_dimensions"]);
                    }
                    if c.get("order").is_some_and(|o| o.is_array()) {
                        rename_list(&mut c["order"]);
                    }
                }
            }
            if let Some(links) = doc.get_mut("links").and_then(|l| l.as_array_mut()) {
                for l in links.iter_mut() {
                    if let Some(m) = l.get("map").and_then(|m| m.as_object()) {
                        l["map"] = Value::Object(renamed_key(m, &old, &new));
                    }
                }
            }
        }
        "cube" => {
            if let Some(cubes) = doc["cubes"].as_array_mut() {
                for c in cubes.iter_mut().filter(|c| is_name(&c["name"], &old)) {
                    c["name"] = json!(new);
                }
            }
            if let Some(links) = doc.get_mut("links").and_then(|l| l.as_array_mut()) {
                for l in links.iter_mut().filter(|l| is_name(&l["name"], &old)) {
                    l["name"] = json!(new);
                }
            }
        }
        "element" | "attribute" => {
            let dn = s(&op["dimension"]);
            if let Some(d) = doc["dimensions"].as_array_mut().and_then(|ds| ds.iter_mut().find(|d| is_name(&d["name"], &dn))) {
                if kind == "element" {
                    if let Some(hs) = d.get_mut("hierarchies").and_then(|h| h.as_object_mut()) {
                        for lines in hs.values_mut() {
                            if let Some(a) = lines.as_array_mut() {
                                for line in a.iter_mut() {
                                    if let Some(t) = line.as_str() {
                                        *line = json!(outline_line(t, &old, &new));
                                    }
                                }
                            }
                        }
                    }
                    if let Some(cons) = d.get("consolidations").and_then(|c| c.as_object()).cloned() {
                        let cons: Map<String, Value> = cons.iter().map(|(k, v)| {
                            let kids: Vec<Value> = v.as_array().map(|a| a.iter().map(|x| match x {
                                Value::Array(p) if p.first().is_some_and(|n| is_name(n, &old)) => {
                                    let mut p = p.clone();
                                    p[0] = json!(new);
                                    Value::Array(p)
                                }
                                Value::String(n) if same(n, &old) => json!(new),
                                other => other.clone(),
                            }).collect()).unwrap_or_default();
                            (if same(k, &old) { new.clone() } else { k.clone() }, Value::Array(kids))
                        }).collect();
                        d["consolidations"] = Value::Object(cons);
                    }
                    match d.get("elements").cloned() {
                        Some(Value::Array(_)) => rename_list(&mut d["elements"]),
                        Some(Value::Object(m)) => d["elements"] = Value::Object(renamed_key(&m, &old, &new)),
                        _ => {}
                    }
                    if is_name(&d["closed_through"], &old) {
                        d["closed_through"] = json!(new);
                    }
                    if is_name(&d["default"], &old) {
                        d["default"] = json!(new);
                    }
                    // Dec 5: a deleted element gives up its name (a retirement rename)
                    if let Some(gone) = d.get_mut("deleted_elements").and_then(|g| g.as_array_mut()) {
                        for g in gone.iter_mut() {
                            if is_name(g, &old) {
                                *g = json!(new);
                            }
                        }
                    }
                    // security step 1a: a grant follows its element
                    for g in d.get_mut("grants").and_then(|g| g.as_array_mut()).into_iter().flatten() {
                        if g.get("element").is_some_and(|e| e.is_string() && is_name(e, &old)) {
                            g["element"] = json!(new);
                        }
                    }
                } else {
                    if let Some(m) = d.get("attributes").and_then(|a| a.as_object()).cloned() {
                        d["attributes"] = Value::Object(renamed_key(&m, &old, &new));
                    }
                    if let Some(els) = d.get_mut("elements").and_then(|e| e.as_object_mut()) {
                        for meta in els.values_mut() {
                            if let Some(m) = meta.get("attributes").and_then(|a| a.as_object()).cloned() {
                                meta["attributes"] = Value::Object(renamed_key(&m, &old, &new));
                            }
                        }
                    }
                    if is_name(&d["display_alias"], &old) {
                        d["display_alias"] = json!(new);
                    }
                    // security step 5a: an attribute's grants follow it
                    for g in d.get_mut("grants").and_then(|g| g.as_array_mut()).into_iter().flatten() {
                        if g.get("attribute").is_some_and(|e| e.is_string() && is_name(e, &old)) {
                            g["attribute"] = json!(new);
                        }
                    }
                }
            }
        }
        _ => {}
    }
    // Security step 4a: a rights rule names its cube, and its slice names dimensions and elements.
    for r in doc.get_mut("rights").and_then(|v| v.as_array_mut()).into_iter().flatten() {
        if !r.is_object() {
            continue;
        }
        if kind == "cube" && is_name(&r["cube"], &old) {
            r["cube"] = json!(new);
        }
        if let Some(sl) = r.get("slice").and_then(|v| v.as_object()).cloned() {
            if kind == "dimension" {
                r["slice"] = Value::Object(renamed_key(&sl, &old, &new));
            } else if kind == "element" {
                let dim = s(&op["dimension"]);
                r["slice"] = Value::Object(sl.iter().map(|(k, v)| (k.clone(), if same(k, &dim) && is_name(v, &old) { json!(new) } else { v.clone() })).collect());
            }
        }
    }
    if let Some(dims) = doc["dimensions"].as_array_mut() {
        for x in dims.iter_mut() {
            let name = s(&x["name"]);
            if let Some(subs) = x.get("subsets").and_then(|v| v.as_object()).cloned() {
                x["subsets"] = Value::Object(subs.iter().map(|(k, v)| (k.clone(), subset(v, &name, op))).collect());
            }
        }
    }
}

// ----- other models' links follow a committed rename (renames.py relink_ops) -------------------

fn source_of(v: &Value) -> (Option<String>, Option<String>) {
    match v {
        Value::String(s) => (Some(s.clone()), None),
        Value::Object(m) => (m.get("dimension").and_then(|d| d.as_str()).map(String::from), m.get("attribute").and_then(|a| a.as_str()).map(String::from)),
        _ => (None, None),
    }
}

/// Does a link declaration (in another model) read what the rename renames in its source?
pub fn link_reads(link: &Value, op: &Value) -> bool {
    let (kind, old) = (s(&op["kind"]), s(&op["from"]));
    let dim = op["dimension"].as_str();
    let empty = Map::new();
    let pins = link["pins"].as_object().unwrap_or(&empty);
    let srcs: Vec<(Option<String>, Option<String>)> = link["map"].as_object().map(|m| m.values().map(source_of).collect()).unwrap_or_default();
    match kind.as_str() {
        "cube" => link["cube"].as_str().is_some_and(|c| same(c, &old)),
        "dimension" => srcs.iter().any(|(d, _)| d.as_deref().is_some_and(|d| same(d, &old))) || pins.keys().any(|k| same(k, &old)),
        "element" => dim.is_some_and(|dd| pins.iter().any(|(k, v)| same(k, dd) && is_name(v, &old))),
        "attribute" => dim.is_some_and(|dd| srcs.iter().any(|(d, a)| d.as_deref().is_some_and(|d| same(d, dd)) && a.as_deref().is_some_and(|a| same(a, &old)))),
        _ => false,
    }
}

/// A link declaration after its source renamed something it reads (in place).
pub fn relink_declaration(link: &mut Value, op: &Value) {
    let (kind, old, new) = (s(&op["kind"]), s(&op["from"]), s(&op["to"]));
    let dim = op["dimension"].as_str().map(String::from);
    if kind == "cube" && is_name(&link["cube"], &old) {
        link["cube"] = json!(new);
    }
    if let Some(m) = link["map"].as_object().cloned() {
        let out: Map<String, Value> = m.into_iter().map(|(k, v)| {
            let (d, a) = source_of(&v);
            let v = if kind == "dimension" && d.as_deref().is_some_and(|d| same(d, &old)) {
                if v.is_string() { json!(new) } else { let mut o = v.clone(); o["dimension"] = json!(new); o }
            } else if kind == "attribute" && v.is_object() && d.as_deref().is_some_and(|d| dim.as_deref().is_some_and(|dd| same(d, dd)))
                && a.as_deref().is_some_and(|a| same(a, &old)) {
                let mut o = v.clone();
                o["attribute"] = json!(new);
                o
            } else {
                v
            };
            (k, v)
        }).collect();
        link["map"] = Value::Object(out);
    }
    if let Some(p) = link["pins"].as_object().cloned() {
        if kind == "dimension" {
            link["pins"] = Value::Object(renamed_key(&p, &old, &new));
        } else if kind == "element" {
            link["pins"] = Value::Object(p.into_iter().map(|(k, v)| {
                let hit = dim.as_deref().is_some_and(|dd| same(&k, dd)) && is_name(&v, &old);
                (k, if hit { json!(new) } else { v })
            }).collect());
        }
    }
}

/// The operations that make a model's links read what `renames`, committed in model `source`,
/// renamed: {"op": "relink", "link", "kind", "dimension"?, "from", "to"}, in order.
pub fn relink_ops(links: &Value, source: &str, renames: &[Value]) -> Vec<Value> {
    let mut out = Vec::new();
    for link in links.as_array().cloned().unwrap_or_default() {
        let mut link = link;
        if !link["model"].as_str().is_some_and(|m| same(m, source)) {
            continue;
        }
        for op in renames {
            if link_reads(&link, op) {
                let mut r = json!({"op": "relink", "link": link["name"], "kind": op["kind"]});
                if op["dimension"].as_str().is_some_and(|d| !d.is_empty()) {
                    r["dimension"] = op["dimension"].clone();
                }
                r["from"] = op["from"].clone();
                r["to"] = op["to"].clone();
                out.push(r);
                relink_declaration(&mut link, op);
            }
        }
    }
    out
}

pub fn relink_document(doc: &mut Value, op: &Value) {
    if let Some(links) = doc.get_mut("links").and_then(|l| l.as_array_mut()) {
        for l in links.iter_mut().filter(|l| is_name(&l["name"], &s(&op["link"]))) {
            relink_declaration(l, op);
        }
    }
}
