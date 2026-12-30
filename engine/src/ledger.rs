// SPDX-License-Identifier: AGPL-3.0-only
//! Stable ids across model changes (stage plan 8a.2): the ledger and the additive check, as in
//! niisa_ref/ledger.py, word for word.
//!
//! A compile given a ledger (the names, in id order, of the model compiled before: an engine
//! directory's model.json) keeps those names at their ids and appends new names in document
//! order. The additive check compares the model compiled before with the new one, by name, and
//! lists every change that could move or lose a committed number; those come with 8b.

use super::{AttrVal, CompileError, Cube, Dim, Model, W};
use crate::meta::normalise;
use serde_json::{json, Value};
use std::collections::HashMap;

/// The ledger of a compiled model (an engine directory's model.json, export_model).
pub fn ledger_of(engine_model: &Value) -> Value {
    let dims: Vec<Value> = engine_model["dims"].as_array().map(|a| a.as_slice()).unwrap_or(&[]).iter()
        .map(|d| json!({"name": d["name"], "elements": d["elements"].as_array().map(|a| a.iter().map(|e| e["name"].clone()).collect::<Vec<_>>()).unwrap_or_default()}))
        .collect();
    let cubes: Vec<Value> = engine_model["cubes"].as_array().map(|a| a.iter().map(|c| c["name"].clone()).collect()).unwrap_or_default();
    json!({"dimensions": dims, "cubes": cubes})
}

fn strs(v: &Value) -> Vec<String> {
    v.as_array().map(|a| a.iter().map(|x| x.as_str().unwrap_or_default().to_string()).collect()).unwrap_or_default()
}

/// The order of `names` (ledger first, then the rest in their order): old index per new index.
fn order(names: &[String], ledger: &[String], what: &str) -> Vec<usize> {
    let mut out: Vec<usize> = Vec::new();
    for n in ledger {
        match names.iter().position(|x| normalise(x) == normalise(n)) {
            Some(i) => out.push(i),
            None => panic!("the ledger's {what} '{n}' is not in the model (the additive check should have refused this)"),
        }
    }
    for i in 0..names.len() {
        if !out.contains(&i) {
            out.push(i);
        }
    }
    out
}

/// Element ids by normalised name only (aliases are not the element they name here).
/// Element ids by normalised name: a map built for the purpose, or a dimension's own index (its
/// live names and aliases, then its deleted elements), which answers the same where no two
/// elements share a name (`Aligned::of` checks that).
enum Names<'a> {
    Map(HashMap<String, u32>),
    Indexed(&'a Dim, HashMap<String, u32>),
}

impl<'a> Names<'a> {
    fn indexed(d: &'a Dim) -> Names<'a> {
        Names::Indexed(d, d.elements.iter().enumerate().filter(|(_, e)| e.deleted).map(|(i, e)| (normalise(&e.name), i as u32)).collect())
    }

    fn get(&self, key: &str) -> Option<u32> {
        match self {
            Names::Map(m) => m.get(key).copied(),
            Names::Indexed(d, deleted) => d.by_name.get(key).copied().filter(|&e| !d.has_aliases || crate::meta::normalises_to(&d.elements[e as usize].name, key))
                .or_else(|| deleted.get(key).copied()),
        }
    }
}

/// A changed dimension whose existing elements all keep their ids and names (no element renamed,
/// each old id holding the same name in the new dimension, no two elements of either sharing a
/// name): an old element can then be told unchanged by id alone, and `differ` lists the ones that
/// are not (deleted flag, type, children or weights).
struct Aligned {
    differ: Vec<u32>,
}

impl Aligned {
    fn of(od: &Dim, nd: &Dim, r: &crate::renames::Renames) -> Option<Aligned> {
        if r.steps.iter().any(|s| s.0 == "element") || nd.elements.len() < od.elements.len() {
            return None;
        }
        if od.elements.iter().zip(&nd.elements).any(|(a, b)| a.name != b.name) {
            return None;
        }
        // Names are unique among live elements (each has its index entry); a deleted element may
        // share one with another element, live or deleted, and then ids by name are not ids.
        let unique = |d: &Dim| {
            let deleted: Vec<String> = d.elements.iter().filter(|e| e.deleted).map(|e| normalise(&e.name)).collect();
            let distinct: std::collections::HashSet<&String> = deleted.iter().collect();
            distinct.len() == deleted.len()
                && deleted.iter().all(|k| !d.by_name.get(k).is_some_and(|&e| normalise(&d.elements[e as usize].name) == *k))
        };
        if !unique(od) || !unique(nd) {
            return None;
        }
        let differ = od.elements.iter().zip(&nd.elements).enumerate().filter(|(_, (a, b))| {
            a.deleted != b.deleted || type_text(a.ntype) != type_text(b.ntype) || a.children.len() != b.children.len()
                || a.children.iter().zip(&b.children).any(|(x, y)| x.0 != y.0 || (x.1.n, x.1.d) != (y.1.n, y.1.d))
        }).map(|(i, _)| i as u32).collect();
        Some(Aligned { differ })
    }
}

/// NIISA_FULL_CHANGES=1: the ways before Dec 24 (structure_changes by name, renumber by an index of every name).
fn full_changes() -> bool {
    std::env::var("NIISA_FULL_CHANGES").is_ok_and(|v| v == "1")
}

fn names_of(dim: &Dim) -> HashMap<String, u32> {
    dim.elements.iter().enumerate().map(|(i, e)| (normalise(&e.name), i as u32)).collect()
}

/// Give the ledger's elements their ids, then the rest in id order. The old-to-new id map, or
/// None when nothing moves.
fn renumber(dim: &mut Dim, names: &[Value]) -> Option<Vec<u32>> {
    // Dec 25: where no two elements share a name, the dimension's own index finds them (names_of
    // made one of every name each compile, 0.3 s at 1M elements). NIISA_FULL_CHANGES=1: names_of.
    let by_name = if dim.names_distinct() && !full_changes() { Names::indexed(dim) } else { Names::Map(names_of(dim)) };
    let mut order: Vec<u32> = Vec::with_capacity(dim.elements.len());
    let mut listed = vec![false; dim.elements.len()];
    let mut key = String::new();
    for n in names {
        let n = n.as_str().unwrap_or_default();
        crate::meta::normalise_into(n, &mut key);
        match by_name.get(&key) {
            Some(e) => {
                order.push(e);
                listed[e as usize] = true;
            }
            None => panic!("the ledger's element '{n}' is not in '{}' (the additive check should have refused this)", dim.name),
        }
    }
    drop(by_name);
    order.extend((0..dim.elements.len() as u32).filter(|&e| !listed[e as usize]));
    if order.iter().enumerate().all(|(i, &e)| i as u32 == e) {
        return None;
    }
    let mut new_id = vec![0u32; order.len()];
    for (new, &old) in order.iter().enumerate() {
        new_id[old as usize] = new as u32;
    }
    // Dec 25: in place, a cycle at a time (each element moved once, not copied into a list of
    // options and out again): position `new` takes the element at `order[new]`.
    let mut done = vec![false; order.len()];
    for start in 0..order.len() {
        if done[start] {
            continue;
        }
        let mut at = start;
        loop {
            done[at] = true;
            let from = order[at] as usize;
            if from == start {
                break;
            }
            dim.elements.swap(at, from);
            at = from;
        }
    }
    for e in &mut dim.elements {
        for c in &mut e.children {
            c.0 = new_id[c.0 as usize];
        }
        for p in &mut e.parents {
            p.0 = new_id[p.0 as usize];
        }
    }
    for h in &mut dim.hierarchies {
        h.1 = new_id[h.1 as usize];
    }
    for v in dim.by_name.values_mut() {
        *v = new_id[*v as usize];
    }
    dim.default = dim.default.map(|d| new_id[d as usize]);
    dim.leafset.lock().unwrap_or_else(|p| p.into_inner()).clear();
    dim.desc.lock().unwrap_or_else(|p| p.into_inner()).clear();
    Some(new_id)
}

type AttrData = Vec<(usize, Vec<(Vec<u32>, AttrVal)>)>;

/// Dimensions, cubes and element ids in ledger order, new ones after (parse_model, after the
/// attribute cubes are generated and before anything else holds an id).
pub(super) fn apply(dims: Vec<Dim>, cubes: Vec<Cube>, attr_data: AttrData, ledger: &Value, kept: &std::collections::HashSet<String>) -> (Vec<Dim>, Vec<Cube>, AttrData) {
    let specs = ledger["dimensions"].as_array().map(|a| a.as_slice()).unwrap_or(&[]);
    let dim_names: Vec<String> = dims.iter().map(|d| d.name.clone()).collect();
    let dim_order = order(&dim_names, &specs.iter().map(|s| s["name"].as_str().unwrap_or_default().to_string()).collect::<Vec<_>>(), "dimension");
    let cube_names: Vec<String> = cubes.iter().map(|c| c.name.clone()).collect();
    // A companion of held inputs (4b.2c) is made again after this, at the end, from the rules.
    let companions: Vec<String> = cube_names.iter().map(|n| normalise(&super::input_cube_name(n))).collect();
    let ledger_cubes: Vec<String> = strs(&ledger["cubes"]).into_iter().filter(|n| !companions.contains(&normalise(n))).collect();
    let cube_order = order(&cube_names, &ledger_cubes, "cube");
    let mut dim_new = vec![0usize; dims.len()];
    for (new, &old) in dim_order.iter().enumerate() {
        dim_new[old] = new;
    }
    let mut cube_new = vec![0usize; cubes.len()];
    for (new, &old) in cube_order.iter().enumerate() {
        cube_new[old] = new;
    }
    let mut old_dims: Vec<Option<Dim>> = dims.into_iter().map(Some).collect();
    let mut dims: Vec<Dim> = dim_order.iter().map(|&o| old_dims[o].take().unwrap()).collect();
    let mut old_cubes: Vec<Option<Cube>> = cubes.into_iter().map(Some).collect();
    let mut cubes: Vec<Cube> = cube_order.iter().map(|&o| old_cubes[o].take().unwrap()).collect();
    for c in &mut cubes {
        for d in &mut c.dims {
            *d = dim_new[*d];
        }
        c.of = c.of.map(|d| dim_new[d]);
    }
    let mut attr_data: AttrData = attr_data.into_iter().map(|(c, v)| (cube_new[c], v)).collect();
    for spec in specs {
        let name = spec["name"].as_str().unwrap_or_default();
        if kept.contains(&normalise(name)) {
            continue; // Dec 25: taken from a model parsed with this ledger (parse_model_from)
        }
        let di = dims.iter().position(|d| normalise(&d.name) == normalise(name)).unwrap();
        let Some(new_id) = renumber(&mut dims[di], spec["elements"].as_array().map(|a| a.as_slice()).unwrap_or(&[])) else { continue };
        for (ci, values) in &mut attr_data {
            let at: Vec<usize> = cubes[*ci].dims.iter().enumerate().filter(|(_, &d)| d == di).map(|(p, _)| p).collect();
            if at.is_empty() {
                continue;
            }
            for (k, _) in values.iter_mut() {
                for &p in &at {
                    k[p] = new_id[k[p] as usize];
                }
            }
        }
    }
    (dims, cubes, attr_data)
}

// ----- the additive check ------------------------------------------------------------------------

/// The elements below `e`, each once, depth first in child order (ledger.py _descendants).
/// The existing elements a new element brings with it: met below `e` through new elements only.
/// What sits under an existing element stays where it was, so the walk stops there (moving Web
/// under a new Online total brings Web, not the 25,000 orders under it).
fn existing_below(dim: &Dim, e: u32, is_old: impl Fn(&str) -> bool) -> Vec<u32> {
    let mut out = Vec::new();
    let mut seen = std::collections::HashSet::from([e]);
    let mut stack: Vec<u32> = dim.elements[e as usize].children.iter().rev().map(|c| c.0).collect();
    while let Some(x) = stack.pop() {
        if !seen.insert(x) {
            continue;
        }
        if is_old(&dim.elements[x as usize].name) {
            out.push(x);
            continue;
        }
        stack.extend(dim.elements[x as usize].children.iter().rev().map(|c| c.0));
    }
    out
}

fn w_text(w: W) -> String {
    if w.d == 1 { w.n.to_string() } else { format!("{}/{}", w.n, w.d) }
}

fn type_text(t: Option<super::NT>) -> String {
    t.map(|t| t.name()).unwrap_or_else(|| "untyped".into())
}

/// The changes from model `old` to model `new` that are not additive (ledger.py
/// structure_changes): by dimension, element and cube as `old` lists them.
pub fn structure_changes(old: &Model, new: &Model) -> Vec<String> {
    structure_changes_with(old, new, &crate::renames::Renames::default())
}

/// structure_changes, old names given their new ones by `r` (8b.1), so a rename is not a removal.
pub fn structure_changes_with(old: &Model, new: &Model, r: &crate::renames::Renames) -> Vec<String> {
    structure_changes_moved(old, new, r, &std::collections::HashSet::new())
}

/// (dimension, element) pairs, normalised, that move_element operations move (8b; ledger.py moved_elements).
pub fn moved_elements(ops: &[serde_json::Value]) -> std::collections::HashSet<(String, String)> {
    ops.iter().filter(|op| op["op"] == "move_element")
        .map(|op| (normalise(op["dimension"].as_str().unwrap_or_default()), normalise(op["element"].as_str().unwrap_or_default()))).collect()
}

/// structure_changes_with, where `moves` (moved_elements) are elements whose parents and weights may change.
pub fn structure_changes_moved(old: &Model, new: &Model, r: &crate::renames::Renames, moves: &std::collections::HashSet<(String, String)>) -> Vec<String> {
    structure_changes_typed(old, new, r, moves, &Retyped::default())
}

/// (dimension, element) pairs and cubes, normalised, whose types set_metadata operations change
/// (8b.2; structure.py retyped).
#[derive(Default)]
pub struct Retyped {
    pub elements: std::collections::HashSet<(String, String)>,
    pub cubes: std::collections::HashSet<String>,
    /// (dimension, leaf), normalised, that add_elements makes totals (8b.2; its inputs move or clear).
    pub grown: std::collections::HashSet<(String, String)>,
    /// Cubes whose dimensions restructure_cube changes (Dec 6), normalised: each added or
    /// removed dimension moves the cells by its added_at element.
    pub reshaped: std::collections::HashSet<String>,
}

/// Does a set_metadata operation change an element's type, or a cube's default type or type
/// dimensions (8b.2; type_dimensions Dec 5)?
pub fn retypes(op: &serde_json::Value) -> bool {
    op["op"] == "set_metadata" && op["set"].as_object().is_some_and(|m| m.contains_key("type") || m.contains_key("default_type") || m.contains_key("type_dimensions"))
}

pub fn retyped(ops: &[serde_json::Value]) -> Retyped {
    let mut out = Retyped::default();
    for op in ops.iter().filter(|op| retypes(op)) {
        let t = &op["target"];
        if let Some(e) = t["element"].as_str() {
            out.elements.insert((normalise(t["dimension"].as_str().unwrap_or_default()), normalise(e)));
        } else if let Some(c) = t["cube"].as_str() {
            out.cubes.insert(normalise(c));
        }
    }
    out
}

/// structure_changes_moved, where `types` (retyped) are elements and cubes whose types may change.
pub fn structure_changes_typed(old: &Model, new: &Model, r: &crate::renames::Renames, moves: &std::collections::HashSet<(String, String)>,
                               types: &Retyped) -> Vec<String> {
    let fast = !full_changes();
    let out = changes_with(old, new, r, moves, types, fast);
    if fast && std::env::var("NIISA_CHECK_CHANGES").is_ok_and(|v| v == "1") {
        let full = changes_with(old, new, r, moves, types, false);
        assert!(out == full, "structure changes by id differ from those by name: {out:?} against {full:?}");
    }
    out
}

fn changes_with(old: &Model, new: &Model, r: &crate::renames::Renames, moves: &std::collections::HashSet<(String, String)>, types: &Retyped,
                fast: bool) -> Vec<String> {
    let is_retyped = |dname: &str, name: &str| {
        [dname.to_string(), r.dimension(dname, false)].iter().any(|d| {
            [name.to_string(), r.element(dname, name, false)].iter().any(|n| types.elements.contains(&(normalise(d), normalise(n))))
        })
    };
    // Dec 10: by the name it had when moved, as well: an element moved and then renamed in one
    // sandbox was refused as placed under its new total (the name a new child shows is the new one).
    let is_moved = |dname: &str, name: &str| {
        [dname.to_string(), r.dimension(dname, false)].iter().any(|d| {
            [name.to_string(), r.element(dname, name, false), r.element(&r.dimension(dname, false), name, true)].iter().any(|n| moves.contains(&(normalise(d), normalise(n))))
        })
    };
    let mut out = Vec::new();
    for od in &old.dims {
        let dname = &od.name;
        if super::is_system_name(dname) {
            continue;
        }
        let Some(nd) = new.dims.iter().find(|d| normalise(&d.name) == normalise(&r.dimension(dname, false))) else {
            out.push(format!("Dimension '{dname}' was removed."));
            continue;
        };
        // Dec 10: a dimension the change leaves as it was (every element with its name, type,
        // children and weights, deleted or not, the same hierarchies) changes nothing below: the
        // look-ups by name take 1 to 3 s for the 250,000 products of the sales model at full size.
        let same = od.elements.len() == nd.elements.len() && od.hierarchies == nd.hierarchies
            && od.elements.iter().zip(&nd.elements).all(|(a, b)| {
                a.name == b.name && a.deleted == b.deleted && type_text(a.ntype) == type_text(b.ntype)
                    && a.children.len() == b.children.len()
                    && a.children.iter().zip(&b.children).all(|(x, y)| x.0 == y.0 && (x.1.n, x.1.d) == (y.1.n, y.1.d))
            });
        if !same {
            // Dec 24 (0.2: a one-element change in a 1M-element dimension took 5 s here): where
            // every existing element keeps its id and name, look names up through the dimensions'
            // own indexes and look only at elements that differ (`Aligned`); otherwise by name, in
            // full. NIISA_CHECK_CHANGES=1 does both and compares.
            let aligned = if fast { Aligned::of(od, nd, r) } else { None };
            if fast && std::env::var("NIISA_DERIVE_LOG").is_ok() {
                match &aligned {
                    Some(a) => eprintln!("changes: '{dname}' by id, {} of {} elements differ", a.differ.len(), od.elements.len()),
                    None => eprintln!("changes: '{dname}' by name"),
                }
            }
            let (old_names, new_names) = match aligned {
                Some(_) => (Names::indexed(od), Names::indexed(nd)),
                None => (Names::Map(od.elements.iter().enumerate().map(|(i, e)| (normalise(&r.element(dname, &e.name, false)), i as u32)).collect()),
                         Names::Map(names_of(nd))),
            };
            // 8b: deleted before or after: its places are free to change (ledger.py gone).
            let gone = |name: &str| {
                let renamed = normalise(&r.element(dname, name, false));
                old_names.get(&renamed).is_some_and(|i| od.elements[i as usize].deleted) || new_names.get(&renamed).is_some_and(|j| nd.elements[j as usize].deleted)
            };
            for (h, root) in &od.hierarchies {
                if !nd.hierarchies.iter().any(|(x, _)| x == h) && !gone(&od.elements[*root as usize].name) {
                    out.push(format!("Hierarchy '{h}' of '{dname}' was removed."));
                }
            }
            for oe in aligned.as_ref().map_or_else(|| od.elements.iter().collect::<Vec<_>>(), |a| a.differ.iter().map(|&i| &od.elements[i as usize]).collect()) {
                let Some(ni) = new_names.get(&normalise(&r.element(dname, &oe.name, false))) else {
                    out.push(format!("Element '{}' of '{dname}' was removed.", oe.name));
                    continue;
                };
                let ne = &nd.elements[ni as usize];
                if oe.deleted || ne.deleted {
                    continue; // delete_element cleared its cells; a restore brings it back where it was
                }
                if type_text(oe.ntype) != type_text(ne.ntype) && !is_retyped(dname, &oe.name) {
                    out.push(format!("Element '{}' of '{dname}' changed type from {} to {}.", oe.name, type_text(oe.ntype), type_text(ne.ntype)));
                }
                let new_children: Vec<(String, W)> = ne.children.iter().map(|&(c, w)| (nd.elements[c as usize].name.clone(), w)).collect();
                if !oe.children.is_empty() && ne.children.is_empty()
                    && !oe.children.iter().all(|&(c, _)| gone(&od.elements[c as usize].name) || is_moved(dname, &od.elements[c as usize].name)) {
                    out.push(format!("Total '{}' of '{dname}' became a leaf (it has no children left).", oe.name));
                    continue;
                }
                if oe.children.is_empty() {
                    if types.grown.contains(&(normalise(dname), normalise(&oe.name))) {
                        continue; // 8b.2: add_elements made it a total; its inputs moved or cleared
                    }
                    if !new_children.is_empty() && !new_children.iter().all(|(n, _)| gone(n)) {
                        let names: Vec<String> = new_children.iter().map(|(n, _)| format!("'{n}'")).collect();
                        out.push(format!("Leaf '{}' of '{dname}' became a total (of {}).", oe.name, names.join(", ")));
                    }
                    continue;
                }
                // By name, as a total may have 100,000 children: where each is, and whether it was met.
                let mut places: HashMap<String, Vec<usize>> = HashMap::with_capacity(new_children.len());
                for (i, (n, _)) in new_children.iter().enumerate().rev() {
                    places.entry(normalise(n)).or_default().push(i); // the first one last, where pop takes it
                }
                let mut met = vec![false; new_children.len()];
                for &(c, w) in &oe.children {
                    let cname = &od.elements[c as usize].name;
                    let renamed = r.element(dname, cname, false);
                    let at = places.get_mut(&normalise(&renamed)).and_then(Vec::pop);
                    if let Some(i) = at {
                        met[i] = true;
                    }
                    if is_moved(dname, cname) || gone(cname) {
                        continue;
                    }
                    match at {
                        None => out.push(format!("'{cname}' is no longer under '{}' in '{dname}'.", oe.name)),
                        Some(i) => {
                            let nw = new_children[i].1;
                            if (nw.n, nw.d) != (w.n, w.d) {
                                out.push(format!("The weight of '{cname}' under '{}' in '{dname}' changed from {} to {}.", oe.name, w_text(w), w_text(nw)));
                            }
                        }
                    }
                }
                for (n, _) in new_children.iter().zip(&met).filter(|(_, met)| !**met).map(|(x, _)| x) {
                    if old_names.get(&normalise(n)).is_some() {
                        if is_moved(dname, n) || gone(n) {
                            continue;
                        }
                        out.push(format!("Existing element '{n}' was placed under existing total '{}' in '{dname}'.", oe.name));
                        continue;
                    }
                    // A new total may bring existing elements with it.
                    for x in existing_below(nd, new_names.get(&normalise(n)).expect("a new child is in the new dimension"), |x| old_names.get(&normalise(x)).is_some()) {
                        let xname = &nd.elements[x as usize].name;
                        if !is_moved(dname, xname) && !gone(xname) {
                            out.push(format!("Existing element '{xname}' was placed under existing total '{}' in '{dname}' (through new element '{n}').", oe.name));
                        }
                    }
                }
            }
        }
        for (a, kind, t) in &od.attributes {
            let renamed = r.element(&format!("#_{dname}_"), a, false);
            match nd.attributes.iter().find(|(x, _, _)| normalise(x) == normalise(&renamed)) {
                None => out.push(format!("Attribute '{a}' of '{dname}' was removed.")),
                Some((_, nk, nt)) if (nk, nt.name()) != (kind, t.name()) => {
                    out.push(format!("Attribute '{a}' of '{dname}' changed from {kind} {} to {nk} {}.", t.name(), nt.name()))
                }
                _ => {}
            }
        }
    }
    for oc in &old.cubes {
        if oc.kind != "model" {
            continue;
        }
        let cname = &oc.name;
        let Some(nc) = new.cubes.iter().find(|c| normalise(&c.name) == normalise(&r.cube(cname, false))) else {
            out.push(format!("Cube '{cname}' was removed."));
            continue;
        };
        let was: Vec<String> = oc.dims.iter().map(|&d| old.dims[d].name.clone()).collect();
        let now: Vec<String> = nc.dims.iter().map(|&d| new.dims[d].name.clone()).collect();
        let reshape = types.reshaped.contains(&normalise(cname)) || types.reshaped.contains(&normalise(&r.cube(cname, false)));
        if was.iter().map(|n| normalise(&r.dimension(n, false))).ne(now.iter().map(|n| normalise(n))) && !reshape {
            out.push(format!("Cube '{cname}' now has dimensions {} (was {}).", now.join(", "), was.join(", ")));
            continue;
        }
        let retyped_cube = types.cubes.contains(&normalise(cname)) || types.cubes.contains(&normalise(&r.cube(cname, false)));
        let type_names = |m: &Model, c: &Cube| -> Vec<String> { c.type_dims.iter().map(|&p| normalise(&m.dims[c.dims[p]].name)).collect() };
        let types_differ = if reshape { type_names(old, oc) != type_names(new, nc) } else { oc.type_dims != nc.type_dims };
        if types_differ && !retyped_cube {
            let show = |m: &Model, c: &Cube| {
                let s: Vec<String> = c.type_dims.iter().map(|&p| m.dims[c.dims[p]].name.clone()).collect();
                if s.is_empty() { "none".to_string() } else { s.join(", ") }
            };
            out.push(format!("Cube '{cname}' now has type dimensions {} (was {}).", show(new, nc), show(old, oc)));
        }
        if oc.default_type.name() != nc.default_type.name() && !retyped_cube {
            out.push(format!("Cube '{cname}' changed its default type from {} to {}.", oc.default_type.name(), nc.default_type.name()));
        }
    }
    out
}

pub const STRUCTURE_SUGGESTION: &str = "Keep every existing element, its children and weights, attribute, hierarchy and cube as they are, and add new ones \
beside them. Moves, deletes, renames and type changes come with 8b; until then compile with --discard-commits to start over without the commits.";

/// Refuse a change that is not additive, naming each change (StructureError).
pub fn check_additive(old: &Model, new: &Model) -> Result<(), CompileError> {
    let changes = structure_changes(old, new);
    if changes.is_empty() {
        return Ok(());
    }
    let n = changes.len();
    Err(CompileError {
        kind: "StructureError",
        problem: format!("The new model changes {n} thing{} the committed data depends on, and only additions keep commits.", if n != 1 { "s" } else { "" }),
        options: changes,
        suggestion: Some(STRUCTURE_SUGGESTION.into()),
    })
}
