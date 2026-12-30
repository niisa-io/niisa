// SPDX-License-Identifier: AGPL-3.0-only
//! What the server shows agents: names, aliases, descriptions, units, types, outlines and rule
//! text, loaded from `api.json` (written by `niisa_ref export`). Element ids are positions, the
//! same as in the engine's model.

use crate::model::XWeight;
use crate::num::Q;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex};

#[derive(Deserialize)]
pub struct Meta {
    pub name: String,
    #[serde(default)]
    pub description: String,
    /// The model's settings (model.py SETTINGS); models compiled before settings get the defaults.
    #[serde(default)]
    pub settings: Settings,
    pub dimensions: Vec<DimMeta>,
    pub cubes: Vec<CubeMeta>,
    /// Links (4b.5): cubes of kind link, filled from other models by the hub.
    #[serde(default)]
    pub links: Vec<LinkMeta>,
    /// Security step 4a: the rights rules as describe_model lists them (compile.rs api_json).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub rights: Vec<serde_json::Value>,
}

/// links.py Link: a link cube's source and how its cells map (4b.5).
#[derive(Deserialize, serde::Serialize, Clone)]
pub struct LinkMeta {
    pub name: String,
    pub model: String,
    pub cube: String,
    /// Source dimension -> element.
    #[serde(default)]
    pub pins: serde_json::Map<String, serde_json::Value>,
    /// Link cube dimension, in the cube's order -> {"dimension": source dimension, "attribute": source attribute or null}.
    pub map: serde_json::Map<String, serde_json::Value>,
}

#[derive(Deserialize, serde::Serialize, Clone, Copy)]
pub struct Settings {
    #[serde(default = "default_max_new_spread_cells")]
    pub max_new_spread_cells: u64,
    /// The decimal separator load_data reads by default: '.' or ','.
    #[serde(default = "default_decimal")]
    pub decimal: char,
    /// The most cells one driving cell of another cube, or a rule of constants alone, may make (4b.0).
    #[serde(default = "default_max_rule_fan_cells")]
    pub max_rule_fan_cells: u64,
}

fn default_max_rule_fan_cells() -> u64 {
    100_000
}

fn default_decimal() -> char {
    '.'
}

fn default_max_new_spread_cells() -> u64 {
    1000
}

impl Default for Settings {
    fn default() -> Self {
        Settings { max_new_spread_cells: default_max_new_spread_cells(), decimal: default_decimal(), max_rule_fan_cells: default_max_rule_fan_cells() }
    }
}

#[derive(Deserialize)]
pub struct DimMeta {
    pub name: String,
    #[serde(default)]
    pub description: String,
    /// (hierarchy name, root element), in the model's order.
    pub hierarchies: Vec<(String, u32)>,
    /// The element a cell stands for when it leaves this dimension out, if the model names one.
    #[serde(default)]
    pub default: Option<u32>,
    /// An alias attribute shown in place of element names in explanations (display_name).
    #[serde(default)]
    pub display_alias: Option<String>,
    /// model.py Dimension.closed_through (Dec 8): the last element whose data is complete.
    #[serde(default)]
    pub closed_through: Option<u32>,
    pub elements: Vec<ElemMeta>,
    /// 8b: deleted: keeps its id and attribute values; no name reaches it.
    #[serde(default)]
    pub deleted: bool,
    /// Declared attributes: (name, kind, type for numeric ones), in declaration order.
    #[serde(default)]
    pub attributes: Vec<(String, String, Option<String>)>,
    /// 8b: deleted attributes: still in `attributes` (ids stay), reached by no name.
    #[serde(default)]
    pub deleted_attributes: Vec<String>,
    /// What an attribute means, by its name as declared (the user, Dec 3).
    #[serde(default)]
    pub attribute_descriptions: HashMap<String, String>,
    /// The standard subsets, then the model's own, checked and resolved by the compiler.
    #[serde(default)]
    pub subsets: Vec<crate::subsets::SubsetDef>,
    /// Normalised name or alias -> element.
    /// Dec 25: Fx hashing (built for a million names each structure change at 1M elements).
    #[serde(skip)]
    by_name: rustc_hash::FxHashMap<String, u32>,
    /// 8b: deleted elements' ids by normalised name (not in by_name; cells move by name).
    #[serde(skip)]
    pub deleted_elements: HashMap<String, u32>,
    /// Committed values of alias attributes: normalised value -> element; and per element, its
    /// (attribute, value) pairs. Names resolve through these after element names.
    #[serde(skip)]
    pub attr_aliases: HashMap<String, u32>,
    #[serde(skip)]
    pub alias_values: HashMap<u32, Vec<(String, String)>>,
    #[serde(skip)]
    leaves_cache: Mutex<HashMap<u32, Arc<Vec<(u32, Q)>>>>,
}

#[derive(Deserialize)]
pub struct ElemMeta {
    pub name: String,
    #[serde(default)]
    pub description: String,
    pub unit: Option<String>,
    #[serde(rename = "type")]
    pub ntype: Option<String>,
    /// Display format (docs/display-formats.md).
    #[serde(default)]
    pub format: Option<String>,
    #[serde(default)]
    pub aliases: Vec<String>,
    pub hierarchy: Option<String>,
    /// (child, exact weight) in definition order.
    #[serde(deserialize_with = "weighted")]
    pub children: Vec<(u32, Q)>,
    /// (parent, exact weight) in definition order.
    #[serde(deserialize_with = "weighted")]
    pub parents: Vec<(u32, Q)>,
    /// 8b: deleted: keeps its id, no name reaches it, in no listing.
    #[serde(default)]
    pub deleted: bool,
}

fn weighted<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Vec<(u32, Q)>, D::Error> {
    let raw: Vec<(u32, XWeight)> = Vec::deserialize(d)?;
    raw.into_iter().map(|(e, w)| w.to_q().map(|q| (e, q)).map_err(serde::de::Error::custom)).collect()
}

/// A weight for output, as the reference writes it: an int when whole, else an exact decimal
/// string when it terminates, else "n/d".
pub fn weight_json(w: Q) -> Value {
    if w.d == 1 {
        return json!(w.n as i64);
    }
    let (mut d, mut twos, mut fives) = (w.d, 0u32, 0u32);
    while d % 2 == 0 {
        d /= 2;
        twos += 1;
    }
    while d % 5 == 0 {
        d /= 5;
        fives += 1;
    }
    if d != 1 {
        return json!(format!("{}/{}", w.n, w.d));
    }
    let places = twos.max(fives);
    let scaled = w.n * (crate::num::pow10(places) / w.d);
    json!(crate::num::Fixed(scaled, places).to_string())
}

/// The outline mark for a weight: '' for 1, '-' for -1, '~' for 0, else '*w '.
pub fn weight_mark(w: Q) -> String {
    match (w.n, w.d) {
        (1, 1) => String::new(),
        (-1, 1) => "-".into(),
        (0, _) => "~".into(),
        _ => match weight_json(w) {
            Value::String(t) => format!("*{t} "),
            v => format!("*{v} "),
        },
    }
}

#[derive(Deserialize)]
pub struct CubeMeta {
    pub name: String,
    /// For an attribute cube: the dimension it describes.
    #[serde(default)]
    pub of: Option<String>,
    /// model, or attribute (generated from a dimension's attributes); later system.
    #[serde(default = "model_kind")]
    pub kind: String,
    #[serde(default)]
    pub description: String,
    /// Indexes into `Meta::dimensions`.
    pub dims: Vec<usize>,
    pub type_dims: Vec<usize>,
    #[serde(default = "default_type_name")]
    pub default_type: String,
    /// The format of cells no type-dimension element formats.
    #[serde(default)]
    pub default_format: Option<String>,
    pub rules: Vec<String>,
    /// Each rule's description (format 1), aligned with `rules`; absent when none has one.
    #[serde(default)]
    pub rule_descriptions: Vec<Option<String>>,
    /// 8b: deleted: keeps its id, rules and cells; no name reaches it.
    #[serde(default)]
    pub deleted: bool,
    /// The order people and agents see the dimensions in (restructure_cube order, Dec 5), as
    /// positions in `dims`; empty: as stored.
    #[serde(default)]
    pub order: Vec<usize>,
}

impl CubeMeta {
    /// The cube's dimensions (indexes into `Meta::dimensions`) in the order they are shown.
    pub fn shown_dims(&self) -> Vec<usize> {
        if self.order.is_empty() { self.dims.clone() } else { self.order.iter().map(|&p| self.dims[p]).collect() }
    }

    /// Positions in `dims`, in the order they are shown.
    pub fn shown_positions(&self) -> Vec<usize> {
        if self.order.is_empty() { (0..self.dims.len()).collect() } else { self.order.clone() }
    }
}

/// Names niisa generates start with '#_', and no model may declare one: the prefix
/// reads the same in every language and cannot clash with a name a person chose.
pub const SYSTEM_PREFIX: &str = "#_";

pub fn is_system_name(name: &str) -> bool {
    normalise(name).starts_with(SYSTEM_PREFIX)
}

/// The cube holding a dimension's attributes: '#_Entity'.
pub fn attribute_cube_name(dimension: &str) -> String {
    format!("{SYSTEM_PREFIX}{dimension}")
}

/// The dimension listing a dimension's attributes: '#_Entity_'.
pub fn attribute_dimension_name(dimension: &str) -> String {
    format!("{SYSTEM_PREFIX}{dimension}_")
}

pub const RESERVED_SUGGESTION: &str = "Choose a name that does not start with '#_'. A dimension's attributes are generated as cube \
'#_<Dimension>' over the dimension and '#_<Dimension>_'.";

/// Names are compared case-insensitively with whitespace collapsed.
/// Dec 25: ASCII with no whitespace but single inner spaces: normalise only lowercases it.
pub fn plain_ascii(name: &str) -> bool {
    let b = name.as_bytes();
    name.is_ascii() && b.first() != Some(&b' ') && b.last() != Some(&b' ')
        && !b.iter().any(|&c| matches!(c, b'\t'..=b'\r')) && !b.windows(2).any(|w| w == b"  ")
}

/// Dec 25: normalise(name) == key, for a `key` that normalise gave, without making a copy when
/// `name` is plain ASCII (then normalise only lowercases it).
pub fn normalises_to(name: &str, key: &str) -> bool {
    if plain_ascii(name) {
        return name.len() == key.len() && name.eq_ignore_ascii_case(key);
    }
    normalise(name) == key
}

/// Dec 25: normalise into `out` (cleared first), so a lookup by name need not make a new String.
pub fn normalise_into(name: &str, out: &mut String) {
    out.clear();
    if name.is_ascii() {
        let mut gap = false;
        for b in name.bytes() {
            if matches!(b, b'\t'..=b'\r' | b' ') {
                gap = !out.is_empty();
            } else {
                if std::mem::take(&mut gap) {
                    out.push(' ');
                }
                out.push(b.to_ascii_lowercase() as char);
            }
        }
        return;
    }
    out.push_str(&normalise(name));
}

pub fn normalise(name: &str) -> String {
    if name.is_ascii() {
        let mut out = String::with_capacity(name.len());
        let mut gap = false;
        for b in name.bytes() {
            if matches!(b, b'\t'..=b'\r' | b' ') {
                gap = !out.is_empty();
            } else {
                if std::mem::take(&mut gap) {
                    out.push(' ');
                }
                out.push(b.to_ascii_lowercase() as char);
            }
        }
        return out;
    }
    name.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase()
}

impl Meta {
    pub fn load(path: &Path) -> Result<Meta, String> {
        Meta::from_value(crate::integrity::read_json(path)?)
            .map_err(|e| format!("{}: {e}", path.display()))
    }

    /// Meta from api.json's content (a compiled model's export_api).
    pub fn from_value(value: serde_json::Value) -> Result<Meta, String> {
        let meta: Meta = serde_json::from_value(value).map_err(|e| e.to_string())?;
        meta.indexed()
    }

    /// Meta from api.json's content without its elements, and each dimension's elements.
    pub(crate) fn from_parts(value: serde_json::Value, elements: Vec<Vec<ElemMeta>>) -> Result<Meta, String> {
        let mut meta: Meta = serde_json::from_value(value).map_err(|e| e.to_string())?;
        for (d, e) in meta.dimensions.iter_mut().zip(elements) {
            d.elements = e;
        }
        meta.indexed()
    }

    fn indexed(self) -> Result<Meta, String> {
        let mut meta = self;
        for d in &mut meta.dimensions {
            for (i, e) in d.elements.iter().enumerate() {
                if e.deleted {
                    d.deleted_elements.insert(normalise(&e.name), i as u32);
                    continue;
                }
                d.by_name.insert(normalise(&e.name), i as u32);
                for a in &e.aliases {
                    d.by_name.insert(normalise(a), i as u32);
                }
            }
            for s in &mut d.subsets {
                if let Some(t) = &mut s.text {
                    t.compiled = t.patterns.iter().map(|p| crate::subsets::compile(p)).collect::<Result<_, _>>()
                        .map_err(|e| format!("subset '{}' of '{}': {e}", s.name, d.name))?;
                }
            }
        }
        Ok(meta)
    }
}

impl DimMeta {
    /// What the dimension's metadata holds, estimated from lengths and capacities (resources.rs):
    /// each element's names, aliases, parents and children, and the name and alias indexes.
    pub fn estimated_bytes(&self) -> usize {
        use crate::resources::{std_map_bytes, str_bytes, vec_bytes};
        let elements: usize = vec_bytes(&self.elements)
            + self.elements.iter().map(|e| {
                str_bytes(&e.name) + str_bytes(&e.description) + e.unit.as_deref().map_or(0, str_bytes)
                    + e.ntype.as_deref().map_or(0, str_bytes) + e.hierarchy.as_deref().map_or(0, str_bytes)
                    + vec_bytes(&e.aliases) + e.aliases.iter().map(|a| str_bytes(a)).sum::<usize>()
                    + vec_bytes(&e.children) + vec_bytes(&e.parents)
            }).sum::<usize>();
        let index = |m: &HashMap<String, u32>| std_map_bytes::<String, u32>(m.capacity()) + m.keys().map(|k| str_bytes(k)).sum::<usize>();
        let aliases: usize = std_map_bytes::<u32, Vec<(String, String)>>(self.alias_values.capacity())
            + self.alias_values.values().map(|v| vec_bytes(v) + v.iter().map(|(a, b)| str_bytes(a) + str_bytes(b)).sum::<usize>()).sum::<usize>();
        let leaves: usize = self.leaves_cache.try_lock().map_or(0, |c| c.values().map(|v| vec_bytes(v) + 32).sum());
        let fx = |m: &rustc_hash::FxHashMap<String, u32>| std_map_bytes::<String, u32>(m.capacity()) + m.keys().map(|k| str_bytes(k)).sum::<usize>();
        elements + fx(&self.by_name) + index(&self.deleted_elements) + index(&self.attr_aliases) + aliases + leaves
            + vec_bytes(&self.subsets) * 4
    }

    /// The element as explanations show it: its display_alias value if it has one, else its name.
    pub fn display_name(&self, eid: u32) -> &str {
        if let Some(a) = &self.display_alias {
            if let Some((_, v)) = self.alias_values.get(&eid).and_then(|vs| vs.iter().find(|(n, _)| n == a)) {
                if !v.is_empty() {
                    return v;
                }
            }
        }
        &self.elements[eid as usize].name
    }

    /// Whether `name` is an element's own name (not an alias).
    pub fn has_name(&self, name: &str) -> bool {
        self.by_name.contains_key(&normalise(name))
    }

    pub fn find(&self, name: &str) -> Option<u32> {
        let key = normalise(name);
        self.by_name.get(&key).or_else(|| self.attr_aliases.get(&key)).copied()
    }

    /// Dec 10: an element (by its name, not an alias) given a new name, in place; false if no
    /// element has the old name.
    pub fn rename_element(&mut self, old: &str, new: &str) -> bool {
        let key = normalise(old);
        let Some(e) = self.by_name.get(&key).copied().filter(|&e| normalise(&self.elements[e as usize].name) == key) else { return false };
        self.by_name.remove(&key);
        self.by_name.insert(normalise(new), e);
        self.elements[e as usize].name = new.to_string();
        true
    }

    /// An element name or legacy alias (not an alias attribute value).
    pub fn find_name(&self, key: &str) -> Option<u32> {
        self.by_name.get(key).copied()
    }

    /// Make the given committed alias values ((element, attribute) -> text) the alias lookup.
    pub fn set_aliases(&mut self, values: &[(Vec<u32>, String)]) {
        self.attr_aliases.clear();
        self.alias_values.clear();
        let mut sorted: Vec<&(Vec<u32>, String)> = values.iter().filter(|(k, _)| self.attributes[k[1] as usize].1 == "alias").collect();
        sorted.sort_by(|a, b| a.0.cmp(&b.0));
        for (k, v) in sorted {
            self.attr_aliases.entry(normalise(v)).or_insert(k[0]);
            self.alias_values.entry(k[0]).or_default().push((self.attributes[k[1] as usize].0.clone(), v.clone()));
        }
    }

    pub fn is_leaf(&self, e: u32) -> bool {
        self.elements[e as usize].children.is_empty()
    }

    pub fn leaf_ids(&self) -> Vec<u32> {
        (0..self.elements.len() as u32).filter(|&e| self.is_leaf(e) && !self.elements[e as usize].deleted).collect()
    }

    /// Whether attribute `name` is deleted (8b).
    pub fn attr_gone(&self, name: &str) -> bool {
        self.deleted_attributes.iter().any(|d| normalise(d) == normalise(name))
    }

    /// (name, kind) per attribute id, a deleted one under a name nothing matches (8b).
    pub fn attr_kinds(&self) -> Vec<(String, String)> {
        self.attributes.iter().map(|a| (if self.attr_gone(&a.0) { format!("\u{0}{}", a.0) } else { a.0.clone() }, a.1.clone())).collect()
    }

    /// The elements' ids, without deleted ones (8b; model.py live).
    pub fn live(&self) -> Vec<u32> {
        (0..self.elements.len() as u32).filter(|&e| !self.elements[e as usize].deleted).collect()
    }

    /// An element's id by name, deleted ones too (model.py id_of).
    pub fn id_of(&self, name: &str) -> Option<u32> {
        let key = normalise(name);
        self.find_name(&key).or_else(|| self.deleted_elements.get(&key).copied())
    }

    /// model.py closed_mark: the last leaf, by element id, that closed_through covers.
    pub fn closed_mark(&self) -> Option<u32> {
        self.closed_through.map(|e| self.leaf_set_under(e).last().copied().unwrap_or(e))
    }

    /// Every leaf under an element (itself if a leaf), including zero-weight ones, ascending.
    pub fn leaf_set_under(&self, e: u32) -> Vec<u32> {
        let mut out = Vec::new();
        let mut stack = vec![e];
        while let Some(x) = stack.pop() {
            let el = &self.elements[x as usize];
            if el.children.is_empty() {
                out.push(x);
            } else {
                stack.extend(el.children.iter().map(|c| c.0));
            }
        }
        out.sort_unstable();
        out.dedup();
        out
    }

    /// Leaf descendants with their effective weight (the sum over paths of the product of the
    /// weights), zeros dropped, in the order Python's Dimension.leaves_under builds them (first
    /// appearance). Cached per element, as the reference caches it.
    pub fn leaves_under(&self, e: u32) -> Arc<Vec<(u32, Q)>> {
        if let Some(v) = self.leaves_cache.lock().unwrap().get(&e) {
            return v.clone();
        }
        let el = &self.elements[e as usize];
        let out = if el.children.is_empty() {
            vec![(e, Q::new(1, 1))]
        } else {
            let mut order: Vec<u32> = Vec::new();
            let mut weight: HashMap<u32, Q> = HashMap::new();
            for &(child, w) in &el.children {
                if w.is_zero() {
                    continue;
                }
                for &(leaf, lw) in self.leaves_under(child).iter() {
                    let add = w.try_mul(lw).expect("weight overflow");
                    match weight.get_mut(&leaf) {
                        Some(x) => *x = x.try_add(add).expect("weight overflow"),
                        None => {
                            order.push(leaf);
                            weight.insert(leaf, add);
                        }
                    }
                }
            }
            order.into_iter().filter(|l| !weight[l].is_zero()).map(|l| (l, weight[&l])).collect()
        };
        let arc = Arc::new(out);
        self.leaves_cache.lock().unwrap().insert(e, arc.clone());
        arc
    }

    /// Consolidated elements with no parent, in definition order.
    pub fn roots(&self) -> Vec<u32> {
        (0..self.elements.len() as u32).filter(|&e| !self.is_leaf(e) && self.elements[e as usize].parents.is_empty()).collect()
    }

    pub fn depth(&self) -> usize {
        fn walk(d: &DimMeta, e: u32, memo: &mut HashMap<u32, usize>) -> usize {
            if let Some(&v) = memo.get(&e) {
                return v;
            }
            let v = 1 + d.elements[e as usize].children.iter().map(|c| walk(d, c.0, memo)).max().unwrap_or(0);
            memo.insert(e, v);
            v
        }
        let mut memo = HashMap::new();
        self.roots().into_iter().map(|r| walk(self, r, &mut memo)).max().unwrap_or(1)
    }

    /// Named hierarchies, then each other root under its own name: what describe_model outlines.
    pub fn tops(&self) -> Vec<(String, u32)> {
        let mut tops = self.hierarchies.clone();
        for r in self.roots() {
            let name = &self.elements[r as usize].name;
            if !tops.iter().any(|(h, e)| *e == r || h == name) {
                tops.push((name.clone(), r));
            }
        }
        tops
    }

    /// A hierarchy as an indented outline: '-' for weight -1, '~' for 0, '*w ' for other weights.
    pub fn outline(&self, root: u32) -> Vec<String> {
        fn walk(d: &DimMeta, e: u32, depth: usize, w: Q, out: &mut Vec<String>) {
            out.push(format!("{}{}{}", "  ".repeat(depth), weight_mark(w), d.elements[e as usize].name));
            for &(c, cw) in &d.elements[e as usize].children {
                walk(d, c, depth + 1, cw, out);
            }
        }
        let mut out = Vec::new();
        walk(self, root, 0, Q::new(1, 1), &mut out);
        out
    }

    pub fn descendants(&self, root: u32) -> Vec<u32> {
        let mut out = vec![root];
        for &(c, _) in &self.elements[root as usize].children {
            out.extend(self.descendants(c));
        }
        out
    }

    pub fn names(&self) -> Vec<String> {
        self.elements.iter().filter(|e| !e.deleted).map(|e| e.name.clone()).collect()
    }
}

// ----- close matches: Python's difflib.get_close_matches, ported exactly ------------------------

/// Closest matching names, case-insensitive, for "did you mean" suggestions (errors.closest).
pub fn closest(name: &str, candidates: &[String], n: usize) -> Vec<String> {
    // A grid naming one missing element in every cell asks the same question many times: answers
    // are remembered by the name, n and a hash of the candidates (a pure function of them).
    use std::hash::{Hash, Hasher};
    static MEMO: std::sync::Mutex<Option<HashMap<(String, usize, u64), Vec<String>>>> = std::sync::Mutex::new(None);
    let mut h = std::collections::hash_map::DefaultHasher::new();
    candidates.hash(&mut h);
    let key = (name.to_string(), n, h.finish());
    if let Some(v) = MEMO.lock().unwrap().as_ref().and_then(|m| m.get(&key)) {
        return v.clone();
    }
    let out = closest_uncached(name, candidates, n);
    let mut memo = MEMO.lock().unwrap();
    let m = memo.get_or_insert_with(HashMap::new);
    if m.len() >= 256 {
        m.clear();
    }
    m.insert(key, out.clone());
    out
}

fn closest_uncached(name: &str, candidates: &[String], n: usize) -> Vec<String> {
    // Python keeps the first position of each lowered name and the last original spelling.
    let mut order: Vec<String> = Vec::new();
    let mut original: HashMap<String, String> = HashMap::new();
    for c in candidates {
        let low = c.to_lowercase();
        if !original.contains_key(&low) {
            order.push(low.clone());
        }
        original.insert(low, c.clone());
    }
    get_close_matches(&name.to_lowercase(), &order, n, 0.5).into_iter().map(|m| original[&m].clone()).collect()
}

fn get_close_matches(word: &str, possibilities: &[String], n: usize, cutoff: f64) -> Vec<String> {
    let b: Vec<char> = word.chars().collect();
    let b2j = b2j(&b);
    let mut bcount: HashMap<char, usize> = HashMap::new();
    for &c in &b {
        *bcount.entry(c).or_default() += 1;
    }
    let mut scored: Vec<(f64, &String)> = Vec::new();
    for x in possibilities {
        let a: Vec<char> = x.chars().collect();
        // difflib's cheap upper bounds first (real_quick_ratio, quick_ratio): the same matches,
        // far fewer full comparisons.
        let total = (a.len() + b.len()) as f64;
        if total > 0.0 && 2.0 * a.len().min(b.len()) as f64 / total < cutoff {
            continue;
        }
        if total > 0.0 {
            let mut avail: HashMap<char, isize> = HashMap::new();
            let mut common = 0usize;
            for &c in &a {
                let n = avail.entry(c).or_insert_with(|| bcount.get(&c).copied().unwrap_or(0) as isize);
                if *n > 0 {
                    common += 1;
                }
                *n -= 1;
            }
            if 2.0 * common as f64 / total < cutoff {
                continue;
            }
        }
        let r = ratio(&a, &b, &b2j);
        if r >= cutoff {
            scored.push((r, x));
        }
    }
    // heapq.nlargest(n, (score, x)): by score, then by string, both descending.
    scored.sort_by(|p, q| q.0.partial_cmp(&p.0).unwrap().then_with(|| q.1.cmp(p.1)));
    scored.into_iter().take(n).map(|(_, x)| x.clone()).collect()
}

/// b2j with autojunk: for sequences of 200 or more, characters in more than 1% are dropped.
fn b2j(b: &[char]) -> HashMap<char, Vec<usize>> {
    let mut map: HashMap<char, Vec<usize>> = HashMap::new();
    for (j, &c) in b.iter().enumerate() {
        map.entry(c).or_default().push(j);
    }
    if b.len() >= 200 {
        let ntest = b.len() / 100 + 1;
        map.retain(|_, v| v.len() <= ntest);
    }
    map
}

fn ratio(a: &[char], b: &[char], b2j: &HashMap<char, Vec<usize>>) -> f64 {
    let total = a.len() + b.len();
    if total == 0 {
        return 1.0;
    }
    let matches: usize = matching_blocks(a, b, b2j).iter().map(|m| m.2).sum();
    2.0 * matches as f64 / total as f64
}

fn find_longest_match(a: &[char], b: &[char], b2j: &HashMap<char, Vec<usize>>, alo: usize, ahi: usize, blo: usize, bhi: usize) -> (usize, usize, usize) {
    let (mut besti, mut bestj, mut bestsize) = (alo, blo, 0usize);
    let mut j2len: HashMap<usize, usize> = HashMap::new();
    for i in alo..ahi {
        let mut newj2len: HashMap<usize, usize> = HashMap::new();
        if let Some(js) = b2j.get(&a[i]) {
            for &j in js {
                if j < blo {
                    continue;
                }
                if j >= bhi {
                    break;
                }
                let k = if j > 0 { j2len.get(&(j - 1)).copied().unwrap_or(0) } else { 0 } + 1;
                newj2len.insert(j, k);
                if k > bestsize {
                    besti = i + 1 - k;
                    bestj = j + 1 - k;
                    bestsize = k;
                }
            }
        }
        j2len = newj2len;
    }
    // Extend with characters dropped as popular (autojunk); a no-op for short names.
    let junk = |c: char| !b2j.contains_key(&c);
    while besti > alo && bestj > blo && !junk(b[bestj - 1]) && a[besti - 1] == b[bestj - 1] {
        besti -= 1;
        bestj -= 1;
        bestsize += 1;
    }
    while besti + bestsize < ahi && bestj + bestsize < bhi && !junk(b[bestj + bestsize]) && a[besti + bestsize] == b[bestj + bestsize] {
        bestsize += 1;
    }
    while besti > alo && bestj > blo && junk(b[bestj - 1]) && a[besti - 1] == b[bestj - 1] {
        besti -= 1;
        bestj -= 1;
        bestsize += 1;
    }
    while besti + bestsize < ahi && bestj + bestsize < bhi && junk(b[bestj + bestsize]) && a[besti + bestsize] == b[bestj + bestsize] {
        bestsize += 1;
    }
    (besti, bestj, bestsize)
}

fn matching_blocks(a: &[char], b: &[char], b2j: &HashMap<char, Vec<usize>>) -> Vec<(usize, usize, usize)> {
    let mut queue = vec![(0, a.len(), 0, b.len())];
    let mut blocks = Vec::new();
    while let Some((alo, ahi, blo, bhi)) = queue.pop() {
        let (i, j, k) = find_longest_match(a, b, b2j, alo, ahi, blo, bhi);
        if k > 0 {
            blocks.push((i, j, k));
            if alo < i && blo < j {
                queue.push((alo, i, blo, j));
            }
            if i + k < ahi && j + k < bhi {
                queue.push((i + k, ahi, j + k, bhi));
            }
        }
    }
    blocks.sort();
    // Collapse adjacent blocks (does not change the total, kept for fidelity).
    let mut out: Vec<(usize, usize, usize)> = Vec::new();
    for (i, j, k) in blocks {
        if let Some(last) = out.last_mut() {
            if last.0 + last.2 == i && last.1 + last.2 == j {
                last.2 += k;
                continue;
            }
        }
        out.push((i, j, k));
    }
    out
}

#[cfg(test)]
mod tests {
    /// Dec 25: normalises_to answers as normalise(name) == key, for every key normalise gives.
    #[test]
    fn normalises_to_is_normalise_then_compare() {
        let names: Vec<String> = (0..128u8).flat_map(|b| {
            let c = b as char;
            vec![format!("A{c}B"), format!("{c}A B{c}"), format!("{c}{c}"), format!("A {c} b"), format!("{c}"), format!("i{c}0001")]
        }).chain(["", "  ", "Ünit  Ä", "ΣΑΣ", "a\u{a0}b", "İ x", "I0000001", "i0000001", "G0001", "Group Four", "group  four"].map(String::from)).collect();
        let keys: Vec<String> = names.iter().map(|n| super::normalise(n)).collect();
        for n in &names {
            for k in &keys {
                assert_eq!(super::normalises_to(n, k), super::normalise(n) == *k, "{n:?} {k:?}");
            }
        }
    }

    /// The quick path for plain names answers as the general one.
    #[test]
    fn normalise_is_the_same_for_every_ascii_gap() {
        let slow = |n: &str| n.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase();
        for b in 0..128u8 {
            let c = b as char;
            for n in [format!("A{c}B"), format!("{c}A B{c}"), format!("{c}{c}"), format!("A {c} b"), format!("{c}")] {
                assert_eq!(super::normalise(&n), slow(&n), "{n:?}");
            }
        }
        for n in ["", "  ", "Ünit  Ä", "ΣΑΣ", "a\u{a0}b", "İ x"] {
            assert_eq!(super::normalise(n), slow(n), "{n:?}");
        }
    }

    use super::*;

    fn s(xs: &[&str]) -> Vec<String> {
        xs.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn close_matches_follow_difflib() {
        // Expected values from Python's difflib.get_close_matches(..., n=5, cutoff=0.5).
        let words = s(&["ape", "apple", "peach", "puppy"]);
        assert_eq!(get_close_matches("appel", &words, 5, 0.5), s(&["apple", "ape"]));
        let names = s(&["Revenue", "Gross Margin", "Opex", "Reporting Amt", "Local Amt"]);
        assert_eq!(closest("revenu", &names, 5), s(&["Revenue"]));
        assert_eq!(closest("amt", &names, 5), s(&["Local Amt"]));
        assert_eq!(closest("REPORTING", &names, 5), s(&["Reporting Amt"]));
    }
}

fn default_type_name() -> String {
    "fixed(2)".into()
}

fn model_kind() -> String {
    "model".into()
}
