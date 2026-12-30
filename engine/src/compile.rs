// SPDX-License-Identifier: AGPL-3.0-only
//! The model compiler: a model directory's model.json (dimensions, hierarchies, consolidations,
//! types, cubes and rule text) into what the engine runs (engine/model.json and api.json), as
//! `niisa_ref export` does, so the production path needs no Python.
//!
//!   niisa compile MODEL_DIR [--out DIR]
//!
//! It is a port of niisa_ref (model.py, rules.py, the planner in incremental.py and export.py)
//! and must agree with it exactly: the same compiled output, and the same errors word for word
//! (tests/test_rust_compile.py compares them). Data in MODEL_DIR/data/<Cube>.parquet or .csv is loaded with
//! the same checks as `niisa load`.

use crate::meta::{attribute_cube_name, attribute_dimension_name, closest, is_system_name, normalise, RESERVED_SUGGESTION, SYSTEM_PREFIX};
use crate::functions::Existence;
use crate::write::{py_repr, py_str_repr};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

#[path = "ledger.rs"]
pub mod ledger;

const MAX_SCALE: u32 = 12;

// ----- errors ----------------------------------------------------------------------------------

#[derive(Debug)]
pub struct CompileError {
    pub kind: &'static str,
    pub problem: String,
    pub options: Vec<String>,
    pub suggestion: Option<String>,
}

impl CompileError {
    pub fn to_json(&self) -> Value {
        json!({"error": self.kind, "problem": self.problem, "valid_options": self.options, "suggestion": self.suggestion})
    }
}

type Res<T> = Result<T, CompileError>;

/// model.py checked_format: a display format from a model document, checked (docs/display-formats.md).
fn checked_format(value: &Value, whose: &str) -> Res<()> {
    let Some(text) = value.as_str() else {
        return Err(model_err(format!("{whose} has format {}, but a format is text.", py_repr(value)), crate::formats::options(),
                             Some(crate::formats::FORMAT_SUGGESTION)));
    };
    match crate::formats::format_problem(text) {
        Some(problem) => Err(model_err(format!("{whose}: {problem}"), crate::formats::options(), Some(crate::formats::FORMAT_SUGGESTION))),
        None => Ok(()),
    }
}

fn model_err(problem: impl Into<String>, options: Vec<String>, suggestion: Option<&str>) -> CompileError {
    CompileError { kind: "ModelError", problem: problem.into(), options, suggestion: suggestion.map(String::from) }
}

fn rule_err(problem: impl Into<String>, options: Vec<String>, suggestion: Option<&str>) -> CompileError {
    CompileError { kind: "RuleError", problem: problem.into(), options, suggestion: suggestion.map(String::from) }
}

fn as_rule_err(rule: &str, e: CompileError) -> CompileError {
    CompileError { kind: "RuleError", problem: format!("In rule '{rule}': {}", e.problem), options: e.options, suggestion: e.suggestion }
}

/// Python's str() of a JSON value, for other modules.
pub(crate) fn py_str_pub(v: &Value) -> String {
    py_str(v)
}

/// Python's str() of a JSON value (for metadata given as non-strings).
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => py_repr(other),
    }
}

/// Python's " ".join(name.split()).
fn collapse(name: &str) -> String {
    // Dec 25: a name with no whitespace but single inner spaces is already collapsed (most are):
    // copied as it is, without the list and join (a million elements a compile).
    if crate::meta::plain_ascii(name) {
        return name.to_string();
    }
    name.split_whitespace().collect::<Vec<_>>().join(" ")
}

// ----- exact weights ---------------------------------------------------------------------------

fn gcd(a: i128, b: i128) -> i128 {
    let (mut a, mut b) = (a.abs(), b.abs());
    while b != 0 {
        (a, b) = (b, a % b);
    }
    a
}

/// An exact rational weight, reduced, with a positive denominator.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct W {
    n: i128,
    d: i128,
}

impl W {
    fn new(n: i128, d: i128) -> W {
        let g = gcd(n, d).max(1);
        let s = if d < 0 { -1 } else { 1 };
        W { n: s * n / g, d: s * d / g }
    }
    fn is_zero(self) -> bool {
        self.n == 0
    }
    /// The weight as the engine reads it from to_json.
    fn exported(self) -> crate::model::XWeight {
        if self.d == 1 { crate::model::XWeight::Int(self.n as i64) } else { crate::model::XWeight::Frac(format!("{}/{}", self.n, self.d)) }
    }
    /// For the engine's JSON: an int, or "n/d".
    pub(crate) fn to_json(self) -> Value {
        if self.d == 1 {
            json!(self.n as i64)
        } else {
            json!(format!("{}/{}", self.n, self.d))
        }
    }
}

/// Python's Fraction(text): "3", "-1/24", "0.001", "1e-3", "+.5" (underscores between digits too).
fn fraction(text: &str) -> Option<W> {
    let t = text.trim().replace('_', "");
    let (neg, body) = match t.strip_prefix('-') {
        Some(r) => (true, r.to_string()),
        None => (false, t.strip_prefix('+').unwrap_or(&t).to_string()),
    };
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    let big = |s: &str| -> Option<i128> { s.parse::<i128>().ok() };
    let v = if let Some((a, b)) = body.split_once('/') {
        if !digits(a) || !digits(b) {
            return None;
        }
        let d = big(b)?;
        if d == 0 {
            return None;
        }
        W::new(big(a)?, d)
    } else {
        let lower = body.to_lowercase();
        let (mant, exp) = match lower.split_once('e') {
            Some((m, e)) => (m.to_string(), e.parse::<i32>().ok()?),
            None => (lower.clone(), 0),
        };
        let (ip, fp) = mant.split_once('.').map(|(a, b)| (a.to_string(), b.to_string())).unwrap_or((mant.clone(), String::new()));
        if (ip.is_empty() && fp.is_empty()) || !(ip.is_empty() || digits(&ip)) || !(fp.is_empty() || digits(&fp)) || (ip.is_empty() && fp.is_empty()) {
            return None;
        }
        let num = big(&format!("{}{}", if ip.is_empty() { "0" } else { &ip }, fp))?;
        let scale = exp - fp.len() as i32;
        if scale >= 0 {
            W::new(num.checked_mul(10i128.checked_pow(scale as u32)?)?, 1)
        } else {
            W::new(num, 10i128.checked_pow((-scale) as u32)?)
        }
    };
    Some(if neg { W::new(-v.n, v.d) } else { v })
}

/// model.parse_weight: from a JSON value or outline text.
pub(crate) fn parse_weight(spec: &Value, place: &str) -> Res<W> {
    weight_at(spec, || place.to_string())
}

/// parse_weight, naming the place only when the weight is refused (a dimension's load parses a
/// weight per child: 1M children made 1M place texts).
fn weight_at(spec: &Value, place: impl FnOnce() -> String) -> Res<W> {
    let parsed = match spec {
        Value::Bool(_) => None,
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Some(W::new(i as i128, 1))
            } else {
                n.as_f64().and_then(|f| fraction(&format!("{f:?}")))
            }
        }
        Value::String(s) => fraction(s),
        other => fraction(&py_str(other)),
    };
    parsed.ok_or_else(|| {
        model_err(
            format!("Weight {} for {} is not a number.", py_repr(spec), place()),
            ["1", "-1", "0", "0.5", "1/24"].map(String::from).to_vec(),
            Some("Give an integer, a decimal or a fraction such as 1/24."),
        )
    })
}

// ----- numeric types ---------------------------------------------------------------------------

/// A cell type. Text cells (comments, codes) hold input only; on every numeric path they
/// count as float (no stored number, never consolidated), so `float` is set for text too.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct NT {
    float: bool,
    text: bool,
    scale: u32,
}

const FIXED2: NT = NT { float: false, text: false, scale: 2 };

impl NT {
    fn name(self) -> String {
        if self.text {
            "text".into()
        } else if self.float {
            "float".into()
        } else {
            format!("fixed({})", self.scale)
        }
    }
    fn json(self) -> Value {
        json!({"kind": self.kind(), "scale": self.scale})
    }
    fn kind(self) -> &'static str {
        if self.text { "text" } else if self.float { "float" } else { "fixed" }
    }
}

/// 8b.2: a type's canonical name and kind ("fixed", "float" or "text"), or None if it is not one.
pub fn type_of(spec: &str) -> Option<(String, &'static str)> {
    parse_type(spec).ok().map(|t| (t.name(), if t.text { "text" } else if t.float { "float" } else { "fixed" }))
}

fn parse_type(spec: &str) -> Res<NT> {
    let text = spec.trim().to_lowercase();
    if text == "float" {
        return Ok(NT { float: true, text: false, scale: 0 });
    }
    if text == "text" {
        return Ok(NT { float: true, text: true, scale: 0 });
    }
    if text == "fixed" {
        return Ok(FIXED2);
    }
    if let Some(inner) = text.strip_prefix("fixed(").and_then(|r| r.strip_suffix(')')) {
        if !inner.is_empty() && inner.bytes().all(|b| b.is_ascii_digit()) {
            if let Ok(n) = inner.parse::<u64>() {
                if n <= MAX_SCALE as u64 {
                    return Ok(NT { float: false, text: false, scale: n as u32 });
                }
            }
        }
    }
    Err(model_err(
        format!("Unknown numeric type '{spec}'."),
        ["fixed", "fixed(0)", "fixed(2)", "fixed(6)", "float", "text"].map(String::from).to_vec(),
        Some(&format!("Use fixed(n) for currency, rates and quantities (n from 0 to {MAX_SCALE}), float for ratios and text for comments or codes.")),
    ))
}

// ----- dimensions ------------------------------------------------------------------------------

#[derive(Clone, PartialEq, Debug)]
struct Elem {
    /// Values of attributes given in the model document, in the order written.
    attr_values: Vec<(String, Value)>,
    name: String,
    description: String,
    unit: Value,
    ntype: Option<NT>,
    /// Display format (docs/display-formats.md); None: the cube's, then the type's.
    format: Option<String>,
    aliases: Vec<String>,
    hierarchy: Option<String>,
    children: Vec<(u32, W)>,
    parents: Vec<(u32, W)>,
    /// 8b: a deleted element keeps its id (the ledger's) and nothing else; no name reaches it.
    deleted: bool,
}

struct Dim {
    /// Declared attributes in order: (name, kind, cell type). Empty: element attributes are
    /// free-form metadata.
    attributes: Vec<(String, String, NT)>,
    name: String,
    description: String,
    elements: Vec<Elem>,
    hierarchies: Vec<(String, u32)>,
    /// Dec 25: Fx hashing (a million names a compile; std's SipHash was a third of get_or_add).
    by_name: rustc_hash::FxHashMap<String, u32>,
    default: Option<u32>,
    /// An alias attribute shown in place of element names in explanations.
    display_alias: Option<String>,
    /// model.py Dimension.closed_through (Dec 8): the last element whose data is complete.
    closed_through: Option<u32>,
    leafset: std::sync::Mutex<HashMap<u32, std::sync::Arc<Vec<bool>>>>,
    /// Alias values, for names in rules (model.py attr_aliases); set before the rules compile.
    aliases: HashMap<String, u32>,
    desc: std::sync::Mutex<HashMap<u32, std::sync::Arc<Vec<bool>>>>,
    /// 8b: a deleted dimension keeps its id and attribute values; no name reaches it.
    deleted: bool,
    /// 8b: deleted attributes (normalised): declared still, so ids stay; no name reaches them.
    attr_deleted: Vec<String>,
    /// What an attribute means, by its name as declared (the user, Dec 3).
    attr_descriptions: Vec<(String, String)>,
    /// Dec 25: some element has an alias in by_name; while none has, every by_name key is the
    /// normalised name of the element it gives (ledger::Names reads it without checking).
    has_aliases: bool,
    /// Dec 25: get_or_add's key buffer.
    key: String,
}

impl crate::subsets::Tree for Dim {
    fn size(&self) -> usize {
        self.elements.len()
    }
    fn gone(&self, e: u32) -> bool {
        self.elements[e as usize].deleted
    }
    fn children_of(&self, e: u32) -> Vec<u32> {
        self.elements[e as usize].children.iter().map(|c| c.0).collect()
    }
    fn parents_of(&self, e: u32) -> Vec<u32> {
        self.elements[e as usize].parents.iter().map(|p| p.0).collect()
    }
}

impl Dim {
    /// Dec 25: what parse_dims made of this dimension, for parse_model_from: without the
    /// aliases rules see (set after the dimensions) and the caches.
    fn copy(&self) -> Dim {
        Dim { attributes: self.attributes.clone(), name: self.name.clone(), description: self.description.clone(), elements: self.elements.clone(),
              hierarchies: self.hierarchies.clone(), by_name: self.by_name.clone(), default: self.default, display_alias: self.display_alias.clone(),
              closed_through: self.closed_through, leafset: Default::default(), aliases: HashMap::new(), desc: Default::default(), deleted: self.deleted,
              attr_deleted: self.attr_deleted.clone(), attr_descriptions: self.attr_descriptions.clone(), has_aliases: self.has_aliases, key: String::new() }
    }

    fn new(name: String, description: String) -> Dim {
        Dim { attributes: Vec::new(), name, description, elements: Vec::new(), hierarchies: Vec::new(), by_name: Default::default(), default: None,
              display_alias: None, closed_through: None, leafset: Default::default(), desc: Default::default(), aliases: HashMap::new(), deleted: false, attr_deleted: Vec::new(), attr_descriptions: Vec::new(), has_aliases: false, key: String::new() }
    }

    fn n(&self) -> usize {
        self.elements.len()
    }

    /// Dec 25: whether no two elements, deleted ones included, share a normalised name. Live
    /// names are distinct (each has its own entry in by_name, aliases aside); only a deleted
    /// element can share one, with another deleted one or with a live element.
    pub(crate) fn names_distinct(&self) -> bool {
        let deleted: Vec<String> = self.elements.iter().filter(|e| e.deleted).map(|e| normalise(&e.name)).collect();
        let distinct: std::collections::HashSet<&String> = deleted.iter().collect();
        distinct.len() == deleted.len()
            && deleted.iter().all(|k| !self.by_name.get(k).is_some_and(|&e| normalise(&self.elements[e as usize].name) == *k))
    }

    fn get_or_add(&mut self, name: &str) -> u32 {
        // Dec 25: the key is made in a buffer kept between calls; a new String only for a new name.
        let mut key = std::mem::take(&mut self.key);
        crate::meta::normalise_into(name, &mut key);
        let found = self.by_name.get(key.as_str()).copied();
        let id = match found {
            Some(i) => i,
            None => {
                let id = self.elements.len() as u32;
                self.elements.push(Elem { attr_values: Vec::new(), name: collapse(name), description: String::new(), unit: Value::Null, ntype: None, format: None, aliases: Vec::new(),
                                          hierarchy: None, children: Vec::new(), parents: Vec::new(), deleted: false });
                self.by_name.insert(key.clone(), id);
                id
            }
        };
        self.key = key;
        id
    }

    fn is_leaf(&self, e: u32) -> bool {
        self.elements[e as usize].children.is_empty()
    }

    fn has(&self, name: &str) -> bool {
        self.by_name.contains_key(&normalise(name))
    }

    fn names(&self) -> Vec<String> {
        self.elements.iter().filter(|e| !e.deleted).map(|e| e.name.clone()).collect()
    }

    /// The attributes without deleted ones (8b; model.py live_attributes).
    fn live_attributes(&self) -> Vec<String> {
        self.attributes.iter().filter(|a| !self.attr_deleted.contains(&normalise(&a.0))).map(|a| a.0.clone()).collect()
    }

    /// (name, kind) per attribute id, a deleted one under a name nothing matches (8b).
    fn attr_kinds(&self) -> Vec<(String, String)> {
        self.attributes.iter().map(|a| (if self.attr_deleted.contains(&normalise(&a.0)) { format!("\u{0}{}", a.0) } else { a.0.clone() }, a.1.clone())).collect()
    }

    /// model.py delete_names: the document's deleted elements, each keeping its id and nothing else (8b).
    /// An element's id by its name, deleted ones too (model.py Dimension.id_of: cells move by name).
    fn element_id(&self, name: &str) -> Option<u32> {
        let n = normalise(name);
        self.by_name.get(&n).copied().or_else(|| self.elements.iter().position(|e| e.deleted && normalise(&e.name) == n).map(|i| i as u32))
    }

    fn delete_names(&mut self, spec: Option<&Value>) -> Res<()> {
        for v in spec.and_then(|v| v.as_array()).into_iter().flatten() {
            let name = py_str(v);
            if self.has(&name) {
                return Err(model_err(format!("Element '{name}' of '{}' is listed as deleted and is in the dimension too.", self.name), vec![name.clone()],
                                     Some("Take it out of 'deleted_elements' to keep it, or out of the dimension to delete it.")));
            }
            let e = self.get_or_add(&name);
            self.elements[e as usize].deleted = true;
            self.by_name.remove(&normalise(&name));
        }
        Ok(())
    }

    /// The element a name or alias names, without the suggestions a refusal builds (resolve):
    /// for tries that may fail, such as the runs of an element list (Nov 28: each failed try
    /// ranked all of a dimension's names, thousands of times for a rule with a long list).
    fn lookup(&self, name: &str) -> Option<u32> {
        let n = normalise(name);
        self.by_name.get(&n).or_else(|| self.aliases.get(&n)).copied()
    }

    fn resolve(&self, name: &str) -> Res<u32> {
        if let Some(i) = self.lookup(name) {
            return Ok(i);
        }
        let names = self.names();
        let mut opts = closest(name, &names, 5);
        if opts.is_empty() {
            opts = names.into_iter().take(10).collect();
        }
        Err(model_err(format!("'{name}' is not an element of dimension '{}'.", self.name), opts,
                      Some("Use one of the closest matches above, or search_elements to find the right name.")))
    }

    fn add_hierarchy(&mut self, hierarchy: &str, outline: &[Value]) -> Res<()> {
        if self.hierarchies.iter().any(|(h, _)| h == hierarchy) {
            return Err(model_err(format!("Dimension '{}' defines hierarchy '{hierarchy}' twice.", self.name), vec![], None));
        }
        let lines: Vec<String> = outline.iter().map(py_str).filter(|l| !l.trim().is_empty()).collect();
        if lines.is_empty() {
            return Err(model_err(format!("Hierarchy '{hierarchy}' in dimension '{}' is empty.", self.name), vec![], None));
        }
        let mut stack: Vec<(usize, u32)> = Vec::new();
        let mut listed: Vec<(u32, Vec<(u32, Value)>)> = Vec::new();
        for raw in &lines {
            let indent = raw.len() - raw.trim_start_matches(' ').len();
            if indent % 2 == 1 {
                return Err(model_err(
                    format!("Line '{}' in hierarchy '{hierarchy}' of '{}' is indented by an odd number of spaces.", raw.trim(), self.name),
                    vec![], Some("Indent each level by exactly two spaces.")));
            }
            let depth = indent / 2;
            let mut text = raw.trim().to_string();
            let mut weight = json!(1);
            let first = text.chars().next().unwrap();
            if "-~+".contains(first) {
                weight = json!(match first { '-' => -1, '~' => 0, _ => 1 });
                text = text[1..].trim().to_string();
            } else if first == '*' {
                let after = &text[1..];
                let (spec, rest) = after.split_once(' ').unwrap_or((after, ""));
                let w = parse_weight(&json!(spec), &format!("'{}' in hierarchy '{hierarchy}' of '{}'", rest.trim(), self.name))?;
                weight = json!({"exact": [w.n.to_string(), w.d.to_string()]});
                text = rest.trim().to_string();
            }
            let element = self.get_or_add(&text);
            if depth == 0 {
                if let Some(&(_, root)) = stack.first() {
                    return Err(model_err(
                        format!("Hierarchy '{hierarchy}' of '{}' has more than one root ('{}' and '{}').", self.name,
                                self.elements[root as usize].name, self.elements[element as usize].name),
                        vec![], Some("Give each hierarchy a single top element, or define the other rollup as its own hierarchy.")));
                }
                stack = vec![(0, element)];
                self.hierarchies.push((hierarchy.to_string(), element));
                continue;
            }
            while stack.last().is_some_and(|s| s.0 >= depth) {
                stack.pop();
            }
            if stack.last().map_or(true, |s| s.0 != depth - 1) {
                return Err(model_err(
                    format!("Element '{}' in hierarchy '{hierarchy}' of '{}' is indented too deeply.", self.elements[element as usize].name, self.name),
                    vec![], Some("Each level must be indented exactly two spaces more than its parent.")));
            }
            let parent = stack.last().unwrap().1;
            match listed.iter_mut().find(|(p, _)| *p == parent) {
                Some((_, v)) => v.push((element, weight)),
                None => listed.push((parent, vec![(element, weight)])),
            }
            stack.push((depth, element));
        }
        for (parent, children) in listed {
            self.set_children(parent, children, Some(hierarchy))?;
        }
        Ok(())
    }

    fn add_consolidations(&mut self, spec: &Map<String, Value>) -> Res<()> {
        let one = json!(1);
        for (parent_name, children) in spec {
            let parent = self.get_or_add(parent_name);
            // (child name, weight) borrowed from the spec: no copy of each child's values (Dec 24).
            let mut items: Vec<(std::borrow::Cow<'_, str>, &Value)> = Vec::new();
            let bad = |item: Value, me: &Self| {
                Err(model_err(format!("Child {} of '{}' in '{}' is not a name or [name, weight].", py_repr(&item), me.elements[parent as usize].name, me.name),
                              vec![], None))
            };
            match children {
                Value::Object(o) => items.extend(o.iter().map(|(k, v)| (std::borrow::Cow::Borrowed(k.as_str()), v))),
                Value::Array(a) => {
                    for c in a {
                        match c {
                            Value::String(name) => items.push((std::borrow::Cow::Borrowed(name.as_str()), &one)),
                            Value::Array(x) if x.len() == 2 => items.push((match &x[0] {
                                Value::String(name) => std::borrow::Cow::Borrowed(name.as_str()),
                                other => std::borrow::Cow::Owned(py_str(other)),
                            }, &x[1])),
                            Value::Array(x) => return bad(Value::Array(x.clone()), self),
                            other => return bad(Value::Array(vec![other.clone()]), self),
                        }
                    }
                }
                _ => {}
            }
            let mut pairs = Vec::with_capacity(items.len());
            for (name, w) in items {
                let child = self.get_or_add(&name);
                pairs.push((child, w));
            }
            self.set_children_ref(parent, pairs, None)?;
        }
        Ok(())
    }

    fn set_children(&mut self, parent: u32, children: Vec<(u32, Value)>, hierarchy: Option<&str>) -> Res<()> {
        let refs: Vec<(u32, &Value)> = children.iter().map(|(c, w)| (*c, w)).collect();
        self.set_children_ref(parent, refs, hierarchy)
    }

    fn set_children_ref(&mut self, parent: u32, children: Vec<(u32, &Value)>, hierarchy: Option<&str>) -> Res<()> {
        let place = format!("'{}' in '{}'", self.elements[parent as usize].name, self.name);
        let mut exact = Vec::with_capacity(children.len());
        for (c, w) in children {
            let w = match w.get("exact") {
                Some(Value::Array(nd)) => W::new(nd[0].as_str().unwrap().parse().unwrap(), nd[1].as_str().unwrap().parse().unwrap()),
                _ => weight_at(w, || format!("'{}' under {place}", self.elements[c as usize].name))?,
            };
            exact.push((c, w));
        }
        let mut seen: rustc_hash::FxHashSet<u32> = rustc_hash::FxHashSet::default(); // Dec 25: Fx (a million children a compile)
        seen.reserve(exact.len());
        for (c, _) in &exact {
            if !seen.insert(*c) {
                return Err(model_err(format!("Element '{}' is listed twice under {place}.", self.elements[*c as usize].name), vec![],
                                     Some("List a child once under each parent; give it the combined weight instead.")));
            }
        }
        let el = &mut self.elements[parent as usize];
        if !el.children.is_empty() {
            if el.children != exact {
                return Err(model_err(
                    format!("Consolidated element {place} is defined twice with different children."), vec![],
                    Some("Define an element's children once; where it appears again, list it without children or with exactly the same children and weights.")));
            }
            return Ok(());
        }
        if el.hierarchy.is_none() {
            el.hierarchy = hierarchy.map(String::from);
        }
        for &(c, w) in &exact {
            self.elements[c as usize].parents.push((parent, w));
        }
        self.elements[parent as usize].children = exact;
        Ok(())
    }

    fn check_acyclic(&self) -> Res<()> {
        let n = self.n();
        let mut state = vec![0u8; n];
        for start in 0..n {
            if state[start] != 0 {
                continue;
            }
            let mut stack: Vec<(u32, usize)> = vec![(start as u32, 0)];
            state[start] = 1;
            while let Some(&mut (e, ref mut i)) = stack.last_mut() {
                let kids = &self.elements[e as usize].children;
                if *i >= kids.len() {
                    state[e as usize] = 2;
                    stack.pop();
                    continue;
                }
                let child = kids[*i].0;
                *i += 1;
                if state[child as usize] == 1 {
                    let mut path: Vec<String> = stack.iter().map(|(x, _)| self.elements[*x as usize].name.clone()).collect();
                    path.push(self.elements[child as usize].name.clone());
                    let from = path.iter().position(|p| *p == self.elements[child as usize].name).unwrap();
                    return Err(model_err(format!("Dimension '{}' has a cycle: {}.", self.name, path[from..].join(" > ")), vec![],
                                         Some("An element cannot sit under itself; remove one of the links.")));
                }
                if state[child as usize] == 0 {
                    state[child as usize] = 1;
                    stack.push((child, 0));
                }
            }
        }
        Ok(())
    }

    fn add_metadata(&mut self, name: &str, meta: &Map<String, Value>) -> Res<()> {
        let e = self.get_or_add(name);
        if let Some(d) = meta.get("description") {
            self.elements[e as usize].description = py_str(d);
        }
        if let Some(u) = meta.get("unit") {
            self.elements[e as usize].unit = u.clone();
        }
        if let Some(t) = meta.get("type") {
            self.elements[e as usize].ntype = Some(parse_type(&py_str(t))?);
        }
        if let Some(f) = meta.get("format").filter(|f| !f.is_null()) {
            checked_format(f, &format!("Element '{}' in '{}'", self.elements[e as usize].name, self.name))?;
            self.elements[e as usize].format = f.as_str().map(String::from);
        }
        if let Some(Value::Object(values)) = meta.get("attributes") {
            let el = &mut self.elements[e as usize];
            for (k, v) in values {
                match el.attr_values.iter_mut().find(|x| &x.0 == k) {
                    Some(slot) => slot.1 = v.clone(),
                    None => el.attr_values.push((k.clone(), v.clone())),
                }
            }
        }
        if let Some(Value::Array(aliases)) = meta.get("aliases") {
            for alias in aliases {
                let a = py_str(alias);
                let key = normalise(&a);
                if let Some(&other) = self.by_name.get(&key) {
                    if other != e {
                        return Err(model_err(
                            format!("Alias '{a}' for '{}' in '{}' collides with '{}'.", self.elements[e as usize].name, self.name,
                                    self.elements[other as usize].name),
                            vec![], Some("Choose an alias that is unique within the dimension.")));
                    }
                }
                self.by_name.insert(key, e);
                self.has_aliases = true;
                self.elements[e as usize].aliases.push(a);
            }
        }
        Ok(())
    }

    fn leaf_ids(&self) -> Vec<u32> {
        (0..self.n() as u32).filter(|&e| self.is_leaf(e)).collect()
    }

    /// Every leaf under e (itself if a leaf), zero weights included.
    fn leaf_set_under(&self, e: u32) -> std::sync::Arc<Vec<bool>> {
        if let Some(s) = self.leafset.lock().unwrap_or_else(|p| p.into_inner()).get(&e) {
            return s.clone();
        }
        let d = self.descendants(e);
        let s: Vec<bool> = d.iter().enumerate().map(|(x, &b)| b && self.is_leaf(x as u32)).collect();
        let rc = std::sync::Arc::new(s);
        self.leafset.lock().unwrap_or_else(|p| p.into_inner()).insert(e, rc.clone());
        rc
    }

    /// e and everything below it.
    fn descendants(&self, e: u32) -> std::sync::Arc<Vec<bool>> {
        if let Some(s) = self.desc.lock().unwrap_or_else(|p| p.into_inner()).get(&e) {
            return s.clone();
        }
        let mut out = vec![false; self.n()];
        let mut stack = vec![e];
        while let Some(x) = stack.pop() {
            if std::mem::replace(&mut out[x as usize], true) {
                continue;
            }
            stack.extend(self.elements[x as usize].children.iter().map(|c| c.0));
        }
        let rc = std::sync::Arc::new(out);
        self.desc.lock().unwrap_or_else(|p| p.into_inner()).insert(e, rc.clone());
        rc
    }

    fn roots(&self) -> Vec<u32> {
        (0..self.n() as u32).filter(|&e| !self.is_leaf(e) && self.elements[e as usize].parents.is_empty()).collect()
    }

    fn view_hierarchies(&self) -> Vec<(String, u32)> {
        let mut out = self.hierarchies.clone();
        for r in self.roots() {
            let name = &self.elements[r as usize].name;
            if !out.iter().any(|(h, x)| *x == r || h == name) {
                out.push((name.clone(), r));
            }
        }
        out
    }

    fn is_tree(&self, root: u32) -> bool {
        let mut seen = vec![false; self.n()];
        let mut stack = vec![root];
        while let Some(e) = stack.pop() {
            if std::mem::replace(&mut seen[e as usize], true) {
                return false;
            }
            for &(c, w) in &self.elements[e as usize].children {
                if w.d != 1 || w.n.abs() >= 1 << 31 {
                    return false;
                }
                stack.push(c);
            }
        }
        true
    }

    fn hierarchy_depth(&self, root: u32) -> usize {
        1 + self.elements[root as usize].children.iter().map(|c| self.hierarchy_depth(c.0)).max().unwrap_or(0)
    }
}

// ----- cubes and the model ---------------------------------------------------------------------

const LINK_KEYS: [&str; 8] = ["name", "model", "cube", "pins", "map", "type", "description", "deleted"];

/// links.py parse_links and the link cubes Model.from_dict makes of them (4b.5): each a read-only
/// cube over the reading model's dimensions the map names, in order. Only what this model knows is
/// checked; the server checks the source when it links the models. Returns the links as api.json
/// carries them.
fn parse_links(specs: Option<&Value>, dims: &[Dim], cubes: &mut Vec<Cube>) -> Res<Vec<Value>> {
    let specs = match specs {
        None | Some(Value::Null) => return Ok(vec![]),
        Some(Value::Array(a)) => a,
        Some(_) => return Err(model_err("The model document's 'links' is not a list.", vec![],
                                        Some(r#"Write "links": [{"name": ..., "model": ..., "cube": ..., "map": {...}}]."#))),
    };
    let names: Vec<String> = dims.iter().map(|d| d.name.clone()).collect();
    let mut parsed = Vec::new();
    for spec in specs {
        let o = spec.as_object().filter(|o| ["name", "model", "cube"].iter().all(|k| o.get(*k).and_then(|v| v.as_str()).is_some_and(|v| !v.is_empty())));
        let Some(o) = o else {
            return Err(model_err("A link needs a name, the model it reads and the cube there.", vec![],
                                 Some(r#"Write {"name": "Payroll Link", "model": "HR", "cube": "Payroll", "map": {"Version": "Version"}}."#)));
        };
        let name = o["name"].as_str().unwrap().to_string();
        if let Some(k) = o.keys().find(|k| !LINK_KEYS.contains(&k.as_str())) {
            return Err(model_err(format!("Link '{name}' has unknown key '{k}'."), strings(&LINK_KEYS), None));
        }
        let pins: Map<String, Value> = match o.get("pins") {
            Some(Value::Object(p)) => p.iter().map(|(k, v)| (k.clone(), json!(py_str(v)))).collect(),
            _ => Map::new(),
        };
        let mut map = Map::new();
        let mut cube_dims = Vec::new();
        if let Some(Value::Object(m)) = o.get("map") {
            for (target, source) in m {
                let Some(d) = dims.iter().position(|d| normalise(&d.name) == normalise(target)) else {
                    return Err(model_err(format!("Link '{name}' maps dimension '{target}', which this model does not have."), closest_or_all(target, &names),
                                         Some("Map the reading model's dimensions (the keys) to the source's.")));
                };
                let src = match source {
                    Value::String(s) => json!({"dimension": s, "attribute": null}),
                    Value::Object(s) if s.get("dimension").is_some_and(|d| d.is_string()) => {
                        json!({"dimension": s["dimension"], "attribute": s.get("attribute").cloned().unwrap_or(Value::Null)})
                    }
                    other => return Err(model_err(format!("Link '{name}' maps '{target}' to {}.", crate::write::py_repr(other)), vec![],
                                                  Some(r#"Name a source dimension, "Version", or {"dimension": "Month", "attribute": "Year"}."#))),
                };
                map.insert(dims[d].name.clone(), src);
                cube_dims.push(d);
            }
        }
        if cube_dims.is_empty() {
            return Err(model_err(format!("Link '{name}' maps no dimension."), vec![], Some("Map at least one of this model's dimensions to the source's.")));
        }
        let ty = o.get("type").map(py_str).unwrap_or_else(|| "fixed(2)".into());
        let link = json!({"name": name, "model": o["model"], "cube": o["cube"], "pins": pins, "map": map});
        parsed.push((link, cube_dims, ty, o.get("deleted") == Some(&json!(true))));
    }
    let mut out = Vec::new();
    for (link, cube_dims, ty, gone) in parsed {
        let name = link["name"].as_str().unwrap().to_string();
        if cubes.iter().any(|c| normalise(&c.name) == normalise(&name)) || is_system_name(&name) {
            return Err(model_err(format!("Link '{name}' has the name of a cube, or a reserved one."), cubes.iter().map(|c| c.name.clone()).collect(),
                                 Some("Give the link its own name.")));
        }
        let default_type = parse_type(&ty)?;
        if default_type.float {
            return Err(model_err(
                format!("Cube '{name}' has default type {}, but a cube's default type must be fixed.", default_type.name()),
                ["fixed(0)", "fixed(2)", "fixed(6)"].map(String::from).to_vec(),
                Some("Give the cube a fixed default such as fixed(6), and type ratio elements float individually.")));
        }
        let source = format!("{}::{}", link["model"].as_str().unwrap(), link["cube"].as_str().unwrap());
        cubes.push(Cube { kind: "link", of: None, source: Some(source.clone()), name, description: format!("Linked from {source} (read only)."),
                          dims: cube_dims, type_dims: vec![], default_type, default_format: None, rules_text: vec![], rule_descriptions: vec![], deleted: gone, rules: vec![], order: vec![], added_at: vec![], removed_at: vec![] });
        if !gone {
            out.push(link); // 8b: a deleted link keeps its cube's id, hidden, and is filled no more
        }
    }
    Ok(out)
}

struct Cube {
    /// "model", "attribute" (generated: the attributes of dimension `of`), "input" (4b.2c) or
    /// "link" (4b.5: a read-only slice of `source`, another model's cube, as "Model::Cube").
    kind: &'static str,
    of: Option<usize>,
    source: Option<String>,
    name: String,
    description: String,
    dims: Vec<usize>,
    type_dims: Vec<usize>,
    default_type: NT,
    /// The format of cells no type-dimension element formats (docs/display-formats.md).
    default_format: Option<String>,
    rules_text: Vec<String>,
    rule_descriptions: Vec<Option<String>>,
    rules: Vec<Rule>,
    /// 8b: deleted: keeps its id, rules and cells; no name reaches it.
    deleted: bool,
    /// The order people and agents see the dimensions in (restructure_cube order, Dec 5), as
    /// positions in dims; empty: as stored. Metadata only: cells are addressed by name.
    order: Vec<usize>,
    /// Where the cube put its cells when a dimension was added to it (restructure_cube add,
    /// Dec 6): (position, element name), resolved to ids once the ledger has numbered them.
    added_at: Vec<(usize, String)>,
    /// Where the cube kept its cells when a dimension was removed from it (restructure_cube
    /// remove, Dec 7; model.py Cube.removed_at): (dimension name normalised, element name),
    /// checked against the dimension where it is used.
    removed_at: Vec<(String, String)>,
}

/// A cube's `removed_at` (model.py Cube.__init__): dimension names to the leaves it kept.
fn cube_removed_at(cname: &str, spec: Option<&Value>) -> Result<Vec<(String, String)>, CompileError> {
    let Some(spec) = spec.filter(|v| !v.is_null()) else { return Ok(vec![]) };
    let Some(map) = spec.as_object().filter(|m| m.values().all(|v| v.is_string())) else {
        return Err(model_err(format!("Cube '{cname}' has a removed_at that is not a map of dimensions to elements."), vec![],
                             Some(r#"Write removed_at like {"Currency": "AUD"}."#)));
    };
    Ok(map.iter().map(|(d, e)| (normalise(d), e.as_str().unwrap_or_default().to_string())).collect())
}

/// A cube's `added_at` (model.py Cube._added_at): its dimensions to the leaves its cells went to.
fn cube_added_at(cname: &str, cdims: &[usize], dims: &[Dim], spec: Option<&Value>) -> Result<Vec<(usize, String)>, CompileError> {
    let Some(spec) = spec.filter(|v| !v.is_null()) else { return Ok(vec![]) };
    let own: Vec<String> = cdims.iter().map(|&d| dims[d].name.clone()).collect();
    let Some(map) = spec.as_object().filter(|m| m.values().all(|v| v.is_string())) else {
        return Err(model_err(format!("Cube '{cname}' has an added_at that is not a map of its dimensions to elements."), own,
                             Some(r#"Write added_at like {"Currency": "AUD"}."#)));
    };
    let mut out = Vec::new();
    for (dname, el) in map {
        let el = el.as_str().unwrap();
        let Some(p) = cdims.iter().position(|&d| normalise(&dims[d].name) == normalise(dname)) else {
            return Err(model_err(format!("Cube '{cname}' has no dimension '{dname}' (added_at)."), own, Some("Use one of the cube's dimensions.")));
        };
        let dim = &dims[cdims[p]];
        if dim.element_id(el).is_none_or(|e| !dim.elements[e as usize].children.is_empty()) {
            return Err(model_err(format!("'{el}' is not a leaf of '{}' (added_at of cube '{cname}').", dim.name), vec![],
                                 Some("Name the leaf the cube's cells went to.")));
        }
        out.push((p, el.to_string()));
    }
    Ok(out)
}

/// A cube's `order` (model.py Cube._order): every dimension once, as positions; empty where it is
/// the stored order or not given.
fn cube_order(cname: &str, own: &[String], order: Option<&Value>) -> Result<Vec<usize>, CompileError> {
    let Some(order) = order.filter(|o| !o.is_null()) else { return Ok(vec![]) };
    let Some(list) = order.as_array().filter(|a| a.iter().all(|x| x.is_string())) else {
        return Err(model_err(format!("Cube '{cname}' has an order that is not a list of its dimensions."), own.to_vec(),
                             Some("Write order as every dimension of the cube once, in the order to show them.")));
    };
    let mut pos: Vec<usize> = Vec::with_capacity(list.len());
    for x in list {
        let x = x.as_str().unwrap();
        let Some(p) = own.iter().position(|n| normalise(n) == normalise(x)) else {
            return Err(model_err(format!("Cube '{cname}' has no dimension '{x}'."), own.to_vec(), Some("Use one of the cube's dimensions.")));
        };
        if pos.contains(&p) {
            return Err(model_err(format!("'{}' is in the order of cube '{cname}' twice.", own[p]), own.to_vec(), Some("Name each dimension once.")));
        }
        pos.push(p);
    }
    if pos.len() != own.len() {
        let missing: Vec<String> = (0..own.len()).filter(|i| !pos.contains(i)).map(|i| format!("'{}'", own[i])).collect();
        return Err(model_err(format!("The order of cube '{cname}' leaves out {}.", missing.join(", ")), own.to_vec(),
                             Some("Name every dimension of the cube once.")));
    }
    Ok(if pos.iter().enumerate().all(|(i, &p)| i == p) { vec![] } else { pos })
}

pub struct Model {
    name: String,
    description: String,
    dims: Vec<Dim>,
    cubes: Vec<Cube>,
    /// Attribute values from the model document, per attribute cube: (cube, [(coord, value)]).
    attr_data: Vec<(usize, Vec<(Vec<u32>, AttrVal)>)>,
    /// Each dimension's subsets, checked and resolved, as api.json carries them (standard first).
    subsets: Vec<Vec<Value>>,
    /// model.py model_settings: the model's settings, defaults filled in.
    settings: Map<String, Value>,
    /// The document's format (model.py document_format): 0 without "format", else 1.
    pub format: u64,
    /// (dimension, subset index) that rule targets name, filled while rules compile (in_rules in api.json).
    /// Dec 11: a Mutex, not a RefCell, so a parsed base can be kept and shared (Api::base_parsed).
    rule_subsets: std::sync::Mutex<std::collections::HashSet<(usize, usize)>>,
    /// The links (4b.5), as api.json carries them for the server that fills them.
    links: Vec<Value>,
    /// Security step 1a: each dimension's grants, checked (grants.py check_grants).
    pub(crate) grants: Vec<Vec<Value>>,
    /// Security step 4a: the rights rules, checked and compiled (rights_rules.py).
    pub(crate) rights_rules: Vec<RightsRule>,
}

/// model.py SETTINGS: the model settings and their defaults.
const SETTINGS: [(&str, u64); 2] = [("max_new_spread_cells", 1000), ("max_rule_fan_cells", 100_000)];
const MAX_SETTING: u64 = 1_000_000_000;
/// model.py DECIMALS: the decimal separators load_data reads (the "decimal" setting, default ".").
pub const DECIMALS: [&str; 2] = [".", ","];

/// model.py model_settings: the document's "settings", checked, defaults for the rest.
fn model_settings(given: Option<&Value>) -> Result<Map<String, Value>, CompileError> {
    // In model.py's order: max_new_spread_cells, decimal, max_rule_fan_cells.
    let mut out: Map<String, Value> = Map::new();
    out.insert("max_new_spread_cells".into(), json!(SETTINGS[0].1));
    out.insert("decimal".into(), json!("."));
    out.insert("max_rule_fan_cells".into(), json!(SETTINGS[1].1));
    let given = match given {
        None | Some(Value::Null) => return Ok(out),
        Some(Value::Object(o)) => o,
        Some(_) => return Err(model_err("The model's 'settings' must be an object.", vec![],
                                        Some("Write \"settings\": {\"max_new_spread_cells\": 1000}."))),
    };
    for (key, value) in given {
        if key == "decimal" {
            match value.as_str().filter(|d| DECIMALS.contains(d)) {
                Some(d) => { out.insert(key.clone(), json!(d)); }
                None => return Err(model_err(
                    format!("Setting 'decimal' must be \".\" or \",\", not {}.", py_repr(value)), strings(&DECIMALS),
                    Some("Write \"decimal\": \",\" when files write 1.234,56, or leave it out for 1234.56."))),
            }
            continue;
        }
        let Some(&(_, default)) = SETTINGS.iter().find(|(k, _)| k == key) else {
            return Err(model_err(format!("Unknown setting '{key}'."), out.keys().cloned().collect(),
                                 Some("Leave it out, or use one of the settings listed.")));
        };
        match value.as_u64().filter(|&v| v <= MAX_SETTING) {
            Some(v) => { out.insert(key.clone(), json!(v)); }
            None => return Err(model_err(
                format!("Setting '{key}' must be a whole number from 0 to {MAX_SETTING}, not {}.", py_repr(value)), vec![],
                Some(&format!("Write \"{key}\": {default} (the default).")))),
        }
    }
    Ok(out)
}

/// A checked attribute value: a fixed-point number (scaled integer at the type's scale) or text.
#[derive(Clone, Debug)]
pub enum AttrVal {
    Num(i128),
    Text(String),
}

impl Model {
    /// Dec 25: an element renamed in a parsed model, as a commit of renames that are labels
    /// changes the document (the element keeps its id; no rule, subset or link names it, or the
    /// rename was not a label). False, and nothing changed, where the rename cannot be applied
    /// so (then the caller parses again). Api::commit_structure keeps the base's parse with it.
    pub(crate) fn rename_element(&mut self, dim: &str, from: &str, to: &str) -> bool {
        let Some(d) = self.dims.iter_mut().find(|d| !d.deleted && normalise(&d.name) == normalise(dim)) else { return false };
        let (old, new) = (normalise(from), normalise(to));
        let Some(&id) = d.by_name.get(&old) else { return false };
        if normalise(&d.elements[id as usize].name) != old || d.elements[id as usize].deleted {
            return false; // an alias, or a deleted element's name
        }
        if old != new && d.by_name.contains_key(&new) {
            return false;
        }
        d.by_name.remove(&old);
        d.by_name.insert(new, id);
        d.elements[id as usize].name = collapse(to);
        true
    }

    fn dim(&self, c: usize, p: usize) -> &Dim {
        &self.dims[self.cubes[c].dims[p]]
    }

    fn dim_index(&self, c: usize, name: &str) -> Res<usize> {
        let cube = &self.cubes[c];
        cube.dims.iter().position(|&d| normalise(&self.dims[d].name) == normalise(name)).ok_or_else(|| {
            model_err(format!("Cube '{}' has no dimension '{name}'.", cube.name), cube.dims.iter().map(|&d| self.dims[d].name.clone()).collect(),
                      Some("Use one of the cube's dimensions."))
        })
    }

    fn cell_type(&self, c: usize, coord: &[u32]) -> NT {
        for &p in &self.cubes[c].type_dims {
            if let Some(t) = self.dim(c, p).elements[coord[p] as usize].ntype {
                return t;
            }
        }
        self.cubes[c].default_type
    }

    fn cube_index(&self, name: &str) -> Res<usize> {
        self.cubes.iter().position(|c| normalise(&c.name) == normalise(name)).ok_or_else(|| {
            model_err(format!("There is no cube '{name}'."), self.cubes.iter().map(|c| c.name.clone()).collect(), Some("Use one of the model's cubes."))
        })
    }
}

/// model.py _declare_attributes: {name: {"kind": alias|text|numeric, "type": fixed(n)}}.
fn declare_attributes(dim: &mut Dim, spec: Option<&Value>) -> Res<()> {
    let Some(spec) = spec.filter(|s| crate::api::truthy(Some(s))) else { return Ok(()) };
    let Some(spec) = spec.as_object() else {
        return Err(model_err(format!("Dimension '{}' has 'attributes' that is not an object of attribute name to declaration.", dim.name), vec![],
                             Some(r#"Write "attributes": {"Region": {"kind": "text"}, "Code": {"kind": "alias"}}."#)));
    };
    for (name, decl) in spec {
        let obj = decl.as_object();
        let kind = obj.and_then(|o| o.get("kind")).cloned().unwrap_or(Value::Null);
        let kind_s = kind.as_str().filter(|k| ["alias", "text", "numeric", "date"].contains(k));
        let Some(kind_s) = kind_s else {
            return Err(model_err(format!("Attribute '{name}' of '{}' has kind {}.", dim.name, py_repr(&kind)),
                                 ["alias", "text", "numeric", "date"].map(String::from).to_vec(),
                                 Some("Use alias for alternative names, text for labels and codes, numeric for numbers, date for dates.")));
        };
        let empty = Map::new();
        let obj = obj.unwrap_or(&empty);
        let nt = if kind_s == "numeric" {
            let nt = parse_type(&obj.get("type").map(py_str).unwrap_or_else(|| "fixed(2)".into()))?;
            if nt.float {
                return Err(model_err(format!("Numeric attribute '{name}' of '{}' has type {}.", dim.name, nt.name()),
                                     ["fixed(0)", "fixed(2)", "fixed(6)"].map(String::from).to_vec(),
                                     Some("Give a numeric attribute a fixed type, such as fixed(0) for flags and codes, or make it a text attribute.")));
            }
            nt
        } else {
            if obj.contains_key("type") {
                return Err(model_err(format!("Attribute '{name}' of '{}' is {kind_s}, which takes no type.", dim.name), vec![],
                                     Some("Remove 'type'; only numeric attributes have one.")));
            }
            NT { float: true, text: true, scale: 0 }
        };
        if dim.attributes.iter().any(|a| normalise(&a.0) == normalise(name)) {
            return Err(model_err(format!("Dimension '{}' declares attribute '{name}' twice.", dim.name), vec![], None));
        }
        match obj.get("description") {
            None | Some(Value::Null) => {}
            Some(Value::String(d)) => {
                if !d.is_empty() {
                    dim.attr_descriptions.push((name.clone(), d.clone()));
                }
            }
            Some(other) => return Err(model_err(format!("Attribute '{name}' of '{}' has description {}.", dim.name, py_repr(other)), vec![],
                                                Some("Write the description as text, such as \"Sales region after the FY24 restructure\"."))),
        }
        dim.attributes.push((name.clone(), kind_s.to_string(), nt));
        if obj.get("deleted") == Some(&json!(true)) {
            dim.attr_deleted.push(normalise(name)); // 8b: kept declared, so every attribute keeps its id
        }
    }
    Ok(())
}

/// Cube.check_input for an attribute value (the cube has no rules and every element is a cell).
fn check_attribute(value: &Value, nt: NT, kind: &str, where_: &str) -> Res<Option<AttrVal>> {
    if nt.text {
        return match value {
            Value::Null => Ok(None),
            Value::String(s) if s.is_empty() => Ok(None),
            Value::String(s) if s.len() > crate::text::MAX_TEXT_BYTES => Err(model_err(
                format!("{where_} gets {} bytes of text, over the limit of {}.", s.len(), crate::text::MAX_TEXT_BYTES), vec![],
                Some("Shorten the text; keep long documents outside the model and store a reference to them."))),
            // a date attribute keeps its dates in ISO form (4b.3, dates.rs)
            Value::String(s) if kind == "date" => match crate::dates::iso(s) {
                Some(day) => Ok(Some(AttrVal::Text(day))),
                None => Err(model_err(format!("{where_} is a date, but {} is not a date.", py_str_repr(s)), vec![], Some(crate::dates::SUGGESTION))),
            },
            Value::String(s) => Ok(Some(AttrVal::Text(s.clone()))),
            other => Err(model_err(format!("{where_} is a text cell, but the value {} is not text.", py_repr(other)), vec![],
                                   Some(&format!(r#"Write text as a JSON string, for example "{}", or "" to clear the cell."#, py_str(other))))),
        };
    }
    if value.is_null() || py_str(value).trim().is_empty() {
        return Ok(None);
    }
    let text = py_str(value);
    let scale = nt.scale;
    let number = match crate::dec::Dec::parse(&text) {
        Some(crate::dec::Parsed::Finite(d)) => d,
        _ => {
            return Err(model_err(format!("{where_} is a fixed({scale}) cell, but the value {text} is not a number."), vec![],
                                 Some(r#"Write numbers as decimal strings, such as "1250.00"; text belongs in text cells."#)))
        }
    };
    use num_bigint::BigInt;
    let largest = crate::dec::Dec::from_big((BigInt::from(10u64).pow(18) - 1u32) / BigInt::from(10u64).pow(scale.max(2) - scale), scale);
    if number.abs().cmp_value(&largest) == std::cmp::Ordering::Greater {
        return Err(model_err(format!("{where_} has value {}, which is too large for its type fixed({scale}): the largest is {}.",
                                     number.to_py_string(), largest.to_py_string()), vec![],
                             Some("Store the measure in a larger unit (thousands or millions), or give it fewer decimal places.")));
    }
    if !number.fits_scale(scale) {
        return Err(model_err(format!("{where_} has value {}, which has more decimals than its type fixed({scale}) allows.", number.to_py_string()),
                             vec![], Some(&format!("Round the value to {scale} decimal places first."))));
    }
    let q = number.quantize(scale);
    use num_traits::{ToPrimitive, Zero};
    Ok(if q.is_zero() { None } else { Some(AttrVal::Num(q.to_i128().expect("18 digits"))) })
}

/// model.py Dimension.alias_problem: the first clash among alias values (element order, then
/// attribute order): an alias equal to another element's name or legacy alias, or one value on
/// two elements.
pub fn alias_problem(dim_name: &str, attrs: &[(String, String)], names: &dyn Fn(&str) -> Option<u32>, elem_name: &dyn Fn(u32) -> String,
                     values: &[(Vec<u32>, String)]) -> Option<(String, String)> {
    let mut seen: HashMap<String, u32> = HashMap::new();
    let mut sorted: Vec<&(Vec<u32>, String)> = values.iter().filter(|(k, _)| attrs[k[1] as usize].1 == "alias").collect();
    sorted.sort_by(|a, b| a.0.cmp(&b.0));
    for (k, v) in sorted {
        let (eid, attr) = (k[0], &attrs[k[1] as usize].0);
        let key = normalise(v);
        if let Some(owner) = names(&key).filter(|&o| o != eid) {
            return Some((format!("Alias '{v}' of '{}' (attribute '{attr}' of '{dim_name}') is the name of element '{}'.", elem_name(eid), elem_name(owner)),
                         "Aliases must not clash with element names; choose another value.".into()));
        }
        if let Some(&other) = seen.get(&key).filter(|&&o| o != eid) {
            return Some((format!("Alias '{v}' (attribute '{attr}' of '{dim_name}') is given to both '{}' and '{}'.", elem_name(other), elem_name(eid)),
                         "Each alias value must belong to one element; clear it on the other element first (in the same write if you like).".into()));
        }
        seen.entry(key).or_insert(eid);
    }
    None
}

/// model.py _attribute_cubes: for each dimension with declared attributes, the generated
/// '#_<Dimension>_' dimension and '#_<Dimension>' cube, and the checked values.
fn attribute_cubes(dims: &mut Vec<Dim>, cubes: &mut Vec<Cube>) -> Res<Vec<(usize, Vec<(Vec<u32>, AttrVal)>)>> {
    let mut out = Vec::new();
    for di in 0..dims.len() {
        if dims[di].attributes.is_empty() {
            continue;
        }
        let dname = dims[di].name.clone();
        let mut adim = Dim::new(attribute_dimension_name(&dname), format!("The attributes of {dname}."));
        for (name, kind, nt) in dims[di].attributes.clone() {
            let mut meta = Map::new();
            meta.insert("type".into(), json!(nt.name()));
            meta.insert("description".into(), json!(format!("{kind} attribute")));
            adim.add_metadata(&name, &meta)?;
        }
        for name in dims[di].attributes.iter().map(|a| a.0.clone()).filter(|n| dims[di].attr_deleted.contains(&normalise(n))).collect::<Vec<_>>() {
            // 8b: a deleted attribute is a deleted element here: its values go
            if let Some(e) = adim.by_name.remove(&normalise(&name)) {
                adim.elements[e as usize].deleted = true;
            }
        }
        // Model names cannot start with '#_', so these never clash with them.
        let cube_name = attribute_cube_name(&dname);
        let ai = dims.len();
        let gone = dims[di].deleted; // 8b: they go with their dimension
        adim.deleted = gone;
        dims.push(adim);
        cubes.push(Cube { kind: "attribute", of: Some(di), source: None, name: cube_name, description: format!("The attributes of {dname}."), dims: vec![di, ai],
                          type_dims: vec![1], default_type: FIXED2, default_format: None, rules_text: vec![], rule_descriptions: vec![], deleted: gone, rules: vec![], order: vec![], added_at: vec![], removed_at: vec![] });
        let dim = &dims[di];
        let attrs = &dim.attributes;
        let mut values: Vec<(Vec<u32>, AttrVal)> = Vec::new();
        for (eid, e) in dim.elements.iter().enumerate() {
            for (attr, value) in &e.attr_values {
                if dim.attr_deleted.contains(&normalise(attr)) {
                    continue; // a deleted attribute's values are not loaded
                }
                let Some(aid) = attrs.iter().position(|a| normalise(&a.0) == normalise(attr)) else {
                    return Err(model_err(format!("Element '{}' of '{dname}' has a value for attribute '{attr}', which '{dname}' does not declare.", e.name),
                                         attrs.iter().map(|a| a.0.clone()).collect(),
                                         Some(ATTRIBUTE_SUGGESTION)));
                };
                let where_ = format!("Attribute '{}' of '{}' in '{dname}'", attrs[aid].0, e.name);
                let coord = vec![eid as u32, aid as u32];
                values.retain(|(k, _)| *k != coord);
                if let Some(v) = check_attribute(value, attrs[aid].2, &attrs[aid].1, &where_)? {
                    values.push((coord, v));
                }
            }
        }
        let texts: Vec<(Vec<u32>, String)> =
            values.iter().filter_map(|(k, v)| if let AttrVal::Text(s) = v { Some((k.clone(), s.clone())) } else { None }).collect();
        let kinds: Vec<(String, String)> = attrs.iter().map(|a| (a.0.clone(), a.1.clone())).collect();
        if let Some((problem, suggestion)) = alias_problem(&dname, &kinds, &|k| dim.by_name.get(k).copied(), &|e| dim.elements[e as usize].name.clone(), &texts) {
            return Err(model_err(problem, vec![], Some(&suggestion)));
        }
        values.sort_by(|a, b| a.0.cmp(&b.0));
        out.push((cubes.len() - 1, values));
    }
    Ok(out)
}

/// model.py FORMATS and the keys format 1 allows.
const FORMATS: [u64; 2] = [0, 1];
const DOC_KEYS: [&str; 8] = ["format", "name", "description", "settings", "dimensions", "cubes", "links", "rights"];
const DIMENSION_KEYS: [&str; 13] = ["name", "description", "hierarchies", "consolidations", "elements", "attributes", "default", "display_alias", "closed_through",
                                     "subsets", "deleted_elements", "deleted", "grants"];
const ELEMENT_KEYS: [&str; 6] = ["description", "unit", "type", "format", "aliases", "attributes"];
const CUBE_KEYS: [&str; 12] = ["name", "description", "kind", "dimensions", "type_dimensions", "rules", "default_type", "default_format", "deleted", "order", "added_at", "removed_at"];
const RULE_KEYS: [&str; 2] = ["rule", "description"];
pub const FORMAT_0_WARNING: &str = "model.json has no \"format\", so it is read as format 0, the syntax before format 1. \
Run niisa upgrade MODEL_DIR to rewrite it as format 1 (docs/model-format.md).";
const ATTRIBUTE_SUGGESTION: &str = "Declare it under the dimension's \"attributes\", such as \"attributes\": {\"Currency\": {\"kind\": \"text\"}} \
(kind alias, text or numeric), or fix its name.";

/// model.py document_format: the document's "format", or 0 when it has none.
fn document_format(doc: &Value) -> Res<u64> {
    let Some(v) = doc.get("format") else { return Ok(0) };
    match v.as_u64() {
        Some(f) if !v.is_f64() && FORMATS.contains(&f) => Ok(f),
        _ => Err(model_err(format!("The model document has format {}, which this version of niisa cannot read.", py_repr(v)),
                           FORMATS.iter().map(|f| f.to_string()).collect(), Some("Write \"format\": 1, the current format."))),
    }
}

/// model.py check_keys: format 1 objects take only the allowed keys.
fn check_keys(spec: &Value, allowed: &[&str], what: &str) -> Res<()> {
    let Some(m) = spec.as_object() else {
        return Err(model_err(format!("{what} is {}, not an object.", py_repr(spec)), strings(allowed), Some("Write it as a JSON object with the keys listed.")));
    };
    for key in m.keys() {
        if !allowed.contains(&key.as_str()) {
            return Err(model_err(format!("{what} has an unknown key '{key}'."), closest_or_all(key, &strings(allowed)), Some("Fix the key's name, or leave it out.")));
        }
    }
    Ok(())
}

/// model.py rule_specs: a cube's rule texts and descriptions. Format 1 takes a string or
/// {"rule": text, "description": text} per rule; format 0 takes strings.
fn rule_specs(spec: Option<&Value>, cube: &str, fmt: u64) -> Res<(Vec<String>, Vec<Option<String>>)> {
    let (mut texts, mut descriptions) = (Vec::new(), Vec::new());
    for (i, item) in spec.and_then(|r| r.as_array()).map(|a| a.as_slice()).unwrap_or(&[]).iter().enumerate() {
        let what = format!("Rule {} of cube '{cube}'", i + 1);
        if fmt > 0 && item.is_object() {
            check_keys(item, &RULE_KEYS, &what)?;
            let Some(text) = item.get("rule").and_then(|t| t.as_str()) else {
                return Err(model_err(format!("{what} has no rule text."), vec![],
                                     Some(r#"Write {"rule": "rule <name> for leaves: [Target] = <expression>", "description": "..."}."#)));
            };
            let description = match item.get("description") {
                None | Some(Value::Null) => None,
                Some(Value::String(d)) => Some(d.clone()).filter(|d| !d.is_empty()),
                Some(_) => return Err(model_err(format!("{what} has a description that is not text."), vec![], Some("Write the description as a JSON string."))),
            };
            texts.push(text.to_string());
            descriptions.push(description);
        } else if fmt > 0 && !item.is_string() {
            return Err(model_err(format!("{what} is {}, not a rule.", py_repr(item)), vec![],
                                 Some(r#"Write the rule as text, or as {"rule": "...", "description": "..."}."#)));
        } else {
            texts.push(py_str(item));
            descriptions.push(None);
        }
    }
    Ok((texts, descriptions))
}

fn spec_label(kind: &str, spec: &Value) -> String {
    if spec.is_object() { format!("{kind} {}", py_repr(spec.get("name").unwrap_or(&json!("?")))) } else { format!("A {}", kind.to_lowercase()) }
}

impl Model {
    /// The dimensions' names, in id order (the ledger's, 8a.4).
    pub fn dim_names(&self) -> Vec<String> {
        self.dims.iter().map(|d| d.name.clone()).collect()
    }
}

/// A dimension's live elements and their children (normalised names), from its document entry
/// alone (no metadata, attributes or checks): enough to tell leaves from totals (Dec 6, G4;
/// model.py outline_dimension). None when the entry does not parse.
pub(crate) fn outline_children(spec: &Value) -> Option<HashMap<String, Vec<String>>> {
    let mut dim = Dim::new(py_str(&spec["name"]), String::new());
    if let Some(Value::Object(h)) = spec.get("hierarchies") {
        for (hname, outline) in h {
            dim.add_hierarchy(hname, outline.as_array().map(|a| a.as_slice()).unwrap_or(&[])).ok()?;
        }
    }
    if let Some(Value::Object(c)) = spec.get("consolidations") {
        dim.add_consolidations(c).ok()?;
    }
    match spec.get("elements") {
        Some(Value::Array(list)) => list.iter().for_each(|e| { dim.get_or_add(&py_str(e)); }),
        Some(Value::Object(map)) => map.keys().for_each(|e| { dim.get_or_add(e); }),
        _ => {}
    }
    dim.delete_names(spec.get("deleted_elements")).ok()?;
    Some(dim.by_name.iter().map(|(n, &e)| {
        (n.clone(), dim.elements[e as usize].children.iter().map(|&(c, _)| normalise(&dim.elements[c as usize].name)).collect())
    }).collect())
}

pub fn parse_model(doc: &Value) -> Res<Model> {
    parse_model_with(doc, None)
}

/// The model a document describes. With a ledger (ledger.rs: the names, in id order, of the
/// model compiled before), those names keep their ids and new ones follow.
pub fn parse_model_with(doc: &Value, ledger_names: Option<&Value>) -> Res<Model> {
    let t = std::time::Instant::now(); // Dec 25: the parse's parts in the derive log
    let fmt = document_format(doc)?;
    if fmt > 0 {
        check_keys(doc, &DOC_KEYS, "The model document")?;
    }
    let dims = parse_dims(doc, fmt, ledger_names)?;
    crate::structure::phase("parse dimensions", t);
    finish_model(doc, fmt, dims, ledger_names, &Default::default(), None)
}

/// parse_model_with's dimensions, as the document gives them (before the attribute cubes and
/// the ledger).
fn parse_dims(doc: &Value, fmt: u64, ledger_names: Option<&Value>) -> Res<Vec<Dim>> {
    let mut dims: Vec<Dim> = Vec::new();
    for spec in doc.get("dimensions").and_then(|d| d.as_array()).map(|a| a.as_slice()).unwrap_or(&[]) {
        if fmt > 0 {
            check_keys(&spec, &DIMENSION_KEYS, &spec_label("Dimension", &spec))?;
        }
        let name = py_str(&spec["name"]);
        let mut dim = Dim::new(name.clone(), spec.get("description").map(py_str).unwrap_or_default());
        // Dec 25: room for the elements the ledger lists (no growing a million times over)
        if let Some(n) = ledger_names.and_then(|l| l["dimensions"].as_array())
            .and_then(|ds| ds.iter().find(|d| d["name"].as_str().is_some_and(|x| x == name)))
            .and_then(|d| d["elements"].as_array()).map(|e| e.len()) {
            dim.elements.reserve(n);
            dim.by_name.reserve(n);
        }
        if is_system_name(&name) {
            return Err(model_err(format!("Dimension '{name}' starts with '{SYSTEM_PREFIX}', which is reserved for the names niisa generates."),
                                 vec![], Some(RESERVED_SUGGESTION)));
        }
        if dims.iter().any(|d| normalise(&d.name) == normalise(&name)) {
            return Err(model_err(format!("Dimension '{name}' is defined twice."), vec![], None));
        }
        if let Some(Value::Object(h)) = spec.get("hierarchies") {
            for (hname, outline) in h {
                dim.add_hierarchy(hname, outline.as_array().map(|a| a.as_slice()).unwrap_or(&[]))?;
            }
        }
        if let Some(Value::Object(c)) = spec.get("consolidations") {
            dim.add_consolidations(c)?;
        }
        match spec.get("elements") {
            Some(Value::Array(list)) => {
                for e in list {
                    dim.add_metadata(&py_str(e), &Map::new())?;
                }
            }
            Some(Value::Object(map)) => {
                for (e, meta) in map {
                    if fmt > 0 && !meta.is_null() {
                        check_keys(meta, &ELEMENT_KEYS, &format!("Element '{e}' of '{name}'"))?;
                    }
                    dim.add_metadata(e, meta.as_object().unwrap_or(&Map::new()))?;
                }
            }
            _ => {}
        }
        if dim.elements.is_empty() {
            return Err(model_err(format!("Dimension '{name}' has no elements."), vec![], None));
        }
        dim.delete_names(spec.get("deleted_elements"))?;
        dim.deleted = spec.get("deleted") == Some(&json!(true));
        dim.check_acyclic()?;
        declare_attributes(&mut dim, spec.get("attributes"))?;
        if fmt > 0 && dim.attributes.is_empty() {
            if let Some(e) = dim.elements.iter().find(|e| !e.attr_values.is_empty()) {
                return Err(model_err(format!("Element '{}' of '{name}' has a value for attribute '{}', which '{name}' does not declare.", e.name, e.attr_values[0].0),
                                     vec![], Some(ATTRIBUTE_SUGGESTION)));
            }
        }
        if let Some(d) = spec.get("default").filter(|d| !d.is_null()) {
            dim.default = Some(dim.resolve(&py_str(d))?);
        }
        if let Some(d) = spec.get("closed_through").filter(|d| !d.is_null()) {
            dim.closed_through = Some(dim.resolve(&py_str(d))?);
        }
        if let Some(given) = spec.get("display_alias").filter(|d| !d.is_null()) {
            let given = py_str(given);
            let aliases: Vec<String> = dim.attributes.iter().filter(|(_, k, _)| k == "alias").map(|(n, _, _)| n.clone()).collect();
            match aliases.iter().find(|n| crate::meta::normalise(n) == crate::meta::normalise(&given)) {
                Some(m) => dim.display_alias = Some(m.clone()),
                None => return Err(model_err(format!("Dimension '{}' names '{given}' as its display_alias, but '{}' has no alias attribute of that name.", dim.name, dim.name),
                                             aliases, Some("Declare it in the dimension's attributes with \"kind\": \"alias\", or name one of the alias attributes listed."))),
            }
        }
        dims.push(dim);
    }
    Ok(dims)
}

/// Dec 25 (one-element changes at 1M elements): parse_model_with for `doc`, the dimensions
/// taken from `base`, the model `base_doc` parsed to with the same ledger, where `doc` differs
/// from `base_doc` in its dimensions only by new elements added at the end of one consolidation
/// (an add_elements under a total). Parsing a million element names again was most of a
/// change's compile. None where the documents differ in any other way in their dimensions: the
/// caller parses. Only the dimensions come from the base; the rest is parsed as always.
pub fn parse_model_from(doc: &Value, ledger_names: &Value, base_doc: &Value, base: &Model) -> Option<Res<Model>> {
    let t = std::time::Instant::now();
    let fmt = document_format(doc).ok()?;
    if fmt != document_format(base_doc).ok()? || (fmt > 0 && check_keys(doc, &DOC_KEYS, "The model document").is_err()) {
        return None;
    }
    let specs = doc.get("dimensions")?.as_array()?;
    let old = base_doc.get("dimensions")?.as_array()?;
    if specs.len() != old.len() {
        return None;
    }
    let mut dims = Vec::with_capacity(specs.len());
    let mut kept = std::collections::HashSet::new();
    let mut patched = 0;
    for (spec, was) in specs.iter().zip(old) {
        let name = spec.get("name")?.as_str()?;
        if was.get("name")?.as_str()? != name {
            return None;
        }
        let from = base.dims.iter().find(|d| d.name == name && !is_system_name(&d.name))?;
        if spec == was {
            dims.push(from.copy());
        } else {
            patched += 1;
            if patched > 1 {
                return None;
            }
            dims.push(patch_dim(from, was, spec, ledger_names, fmt)?);
        }
        kept.insert(normalise(name));
    }
    crate::structure::phase("parse dimensions (from the base)", t);
    Some(finish_model(doc, fmt, dims, Some(ledger_names), &kept, Some(base)))
}

/// NIISA_CHECK_DIM_PATCH: where two models' dimensions differ, field by field (the caches
/// aside), or their attribute values or subsets; None where they do not.
pub fn dims_differ(a: &Model, b: &Model) -> Option<String> {
    if a.dims.len() != b.dims.len() {
        return Some(format!("{} / {} dimensions", a.dims.len(), b.dims.len()));
    }
    if a.subsets != b.subsets {
        return Some("the subsets".into());
    }
    if format!("{:?}", a.attr_data) != format!("{:?}", b.attr_data) {
        return Some("the attribute values".into());
    }
    for (x, y) in a.dims.iter().zip(&b.dims) {
        let d = &x.name;
        if x.elements != y.elements {
            return Some(match (0..x.elements.len().min(y.elements.len())).find(|&i| x.elements[i] != y.elements[i]) {
                Some(i) => format!("'{d}' element {i}: {:?} / {:?}", x.elements[i], y.elements[i]),
                None => format!("'{d}' has {} / {} elements", x.elements.len(), y.elements.len()),
            });
        }
        let fields = [("name", x.name == y.name), ("description", x.description == y.description), ("hierarchies", x.hierarchies == y.hierarchies),
                      ("by_name", x.by_name == y.by_name), ("default", x.default == y.default), ("display_alias", x.display_alias == y.display_alias),
                      ("closed_through", x.closed_through == y.closed_through), ("aliases", x.aliases == y.aliases), ("deleted", x.deleted == y.deleted),
                      ("attr_deleted", x.attr_deleted == y.attr_deleted), ("attr_descriptions", x.attr_descriptions == y.attr_descriptions),
                      ("has_aliases", x.has_aliases == y.has_aliases), ("attributes", x.attributes == y.attributes)];
        if let Some((f, _)) = fields.iter().find(|(_, same)| !same) {
            return Some(format!("'{d}' {f}"));
        }
    }
    None
}

/// A copy of `base` (parsed from `was`) with what `spec` adds: new elements in one of its
/// consolidations, nothing else changed. None where `spec` differs in any other way, where a
/// new name is taken (an element, a deleted one or an alias), or where the base has elements
/// the ledger does not list (their ids would then interleave with the new ones).
fn patch_dim(base: &Dim, was: &Value, spec: &Value, ledger_names: &Value, fmt: u64) -> Option<Dim> {
    let (w, s) = (was.as_object()?, spec.as_object()?);
    if w.get("deleted_elements") != s.get("deleted_elements") {
        return patch_deletes(base, w, s, ledger_names);
    }
    // Every key but these two as it was ("attributes" may be new: add_attribute).
    let open = |k: &&String| *k != "attributes" && *k != "consolidations";
    if !w.keys().filter(open).eq(s.keys().filter(open)) || w.iter().filter(|(k, _)| open(k)).any(|(k, v)| s.get(k) != Some(v)) {
        return None;
    }
    let mut dim = if w.get("consolidations") == s.get("consolidations") { base.copy() } else { patch_children(base, w, s, ledger_names)? };
    if w.get("attributes") != s.get("attributes") {
        // The declarations made again, as parse_dims makes them; the values stay with the elements.
        dim.attributes.clear();
        dim.attr_descriptions.clear();
        dim.attr_deleted.clear();
        declare_attributes(&mut dim, s.get("attributes")).ok()?;
        if fmt > 0 && dim.attributes.is_empty() && dim.elements.iter().any(|e| !e.attr_values.is_empty()) {
            return None;
        }
        if let Some(given) = s.get("display_alias").filter(|d| !d.is_null()) {
            let given = py_str(given);
            dim.display_alias = Some(dim.attributes.iter().find(|(n, k, _)| k == "alias" && normalise(n) == normalise(&given))?.0.clone());
        }
    }
    Some(dim)
}

/// Dec 25: patch_dim for leaves deleted (delete_element) or brought back (a revert, a restore):
/// `deleted_elements` gains or loses them, the consolidations naming them lose or regain them,
/// and the "elements" entries for them go or come back; nothing else differs. A copy of `base`
/// with them marked deleted (or live again), as parse_dims makes them. None for anything else:
/// a total, an element in a hierarchy's outline, aliases, more than 1,000, a base with elements
/// the ledger does not list. NIISA_CHECK_DIM_PATCH compares with the full parse.
fn patch_deletes(base: &Dim, w: &Map<String, Value>, s: &Map<String, Value>, ledger_names: &Value) -> Option<Dim> {
    let open = |k: &&String| !matches!(k.as_str(), "consolidations" | "deleted_elements" | "elements");
    if !w.keys().filter(open).eq(s.keys().filter(open)) || w.iter().filter(|(k, _)| open(k)).any(|(k, v)| s.get(k) != Some(v)) || base.has_aliases {
        return None;
    }
    let listed = ledger_names["dimensions"].as_array()?.iter().find(|d| d["name"].as_str().is_some_and(|x| normalise(x) == normalise(&base.name)))?["elements"].as_array()?.len();
    if listed != base.elements.len() {
        return None;
    }
    let names = |m: &Map<String, Value>| -> Option<Vec<String>> {
        match m.get("deleted_elements") {
            None => Some(Vec::new()),
            Some(Value::Array(a)) => a.iter().map(|v| v.as_str().map(str::to_string)).collect(),
            _ => None,
        }
    };
    let (wd, sd) = (names(w)?, names(s)?);
    let (wk, sk): (HashSet<String>, HashSet<String>) = (wd.iter().map(|n| normalise(n)).collect(), sd.iter().map(|n| normalise(n)).collect());
    if wk.len() != wd.len() || sk.len() != sd.len() {
        return None;
    }
    // Deleting: the spec's list is the base's and more; bringing back: the base's less some.
    let deleting = wk.is_subset(&sk);
    if !deleting && !sk.is_subset(&wk) {
        return None;
    }
    let (more, less) = if deleting { (&sd, &wk) } else { (&wd, &sk) };
    let moved: Vec<&String> = more.iter().filter(|n| !less.contains(&normalise(n))).collect();
    if moved.is_empty() || moved.len() > 1000 || (deleting && wd.iter().ne(sd.iter().take(wd.len()))) {
        return None;
    }
    let keys: HashSet<String> = moved.iter().map(|n| normalise(n)).collect();
    // The "elements" entries: only the moved ones' may go (or come back).
    let (we, se) = (w.get("elements"), s.get("elements"));
    let (big, small) = if deleting { (we, se) } else { (se, we) };
    match (big, small) {
        (None, None) => {}
        (Some(Value::Object(b)), small) => {
            let empty = Map::new();
            let sm: &Map<String, Value> = match small { Some(Value::Object(m)) => m, None => &empty, _ => return None };
            if sm.len() > b.len() || sm.iter().any(|(k, v)| b.get(k) != Some(v)) || b.keys().any(|k| !sm.contains_key(k) && !keys.contains(&normalise(k))) {
                return None;
            }
        }
        (Some(Value::Array(b)), small) => {
            let empty: Vec<Value> = Vec::new();
            let sm: &Vec<Value> = match small { Some(Value::Array(a)) => a, None => &empty, _ => return None };
            if !b.iter().filter(|v| !v.as_str().is_some_and(|n| keys.contains(&normalise(n)))).eq(sm.iter()) {
                return None;
            }
        }
        _ => return None,
    }
    // The consolidations: the same keys; where a list differs, the bigger one is the smaller
    // with moved names in it.
    // borrowed, not copied: a million-element dimension's are most of its document (Dec 26)
    let none = Map::new();
    let (wc, sc) = match (w.get("consolidations"), s.get("consolidations")) {
        (None, None) => (&none, &none),
        (Some(Value::Object(a)), Some(Value::Object(b))) => (a, b),
        _ => return None,
    };
    if !wc.keys().eq(sc.keys()) {
        return None;
    }
    let item = |c: &Value| -> Option<(String, Value)> {
        match c {
            Value::String(n) => Some((n.clone(), json!(1))),
            Value::Array(x) if x.len() == 2 => Some((x[0].as_str()?.to_string(), x[1].clone())),
            _ => None,
        }
    };
    let mut changed: Vec<(&String, &Vec<Value>)> = Vec::new();
    for ((k, a), (_, b)) in wc.iter().zip(sc) {
        if a == b {
            continue;
        }
        let (a, b) = (a.as_array()?, b.as_array()?);
        let (bigger, smaller) = if deleting { (a, b) } else { (b, a) };
        let mut rest = Vec::with_capacity(smaller.len());
        for c in bigger {
            if !keys.contains(&normalise(&item(c)?.0)) {
                rest.push(c);
            }
        }
        if !rest.iter().copied().eq(smaller.iter()) || keys.contains(&normalise(k)) {
            return None;
        }
        changed.push((k, b));
    }
    let mut dim = base.copy();
    if deleting {
        for n in &moved {
            let id = *dim.by_name.get(&normalise(n))?;
            let e = &dim.elements[id as usize];
            if normalise(&e.name) != normalise(n) || e.deleted || !e.children.is_empty() || e.hierarchy.is_some() {
                return None;
            }
            for &(p, _) in &e.parents.clone() {
                dim.elements[p as usize].children.retain(|&(c, _)| c != id);
            }
            dim.by_name.remove(&normalise(n));
            dim.elements[id as usize] = Elem { attr_values: Vec::new(), name: collapse(n), description: String::new(), unit: Value::Null, ntype: None, format: None,
                                              aliases: Vec::new(), hierarchy: None, children: Vec::new(), parents: Vec::new(), deleted: true };
        }
        // Every list that changed lost only those, which the loop took out.
        for (k, list) in &changed {
            let p = *dim.by_name.get(&normalise(k))?;
            if dim.elements[p as usize].children.len() != list.len() {
                return None;
            }
        }
    } else {
        let mut ids = HashMap::new();
        for n in &moved {
            let k = normalise(n);
            if dim.by_name.contains_key(&k) {
                return None;
            }
            let id = dim.elements.iter().position(|e| e.deleted && normalise(&e.name) == k)? as u32;
            dim.elements[id as usize].deleted = false;
            dim.by_name.insert(k.clone(), id);
            ids.insert(k, id);
        }
        // Each list that changed is made again from the spec, in its order, and each element
        // brought back takes its parents in the consolidations' order, as the parse gives them.
        for (k, list) in &changed {
            let p = *dim.by_name.get(&normalise(k))?;
            let old: HashMap<u32, W> = dim.elements[p as usize].children.iter().cloned().collect();
            let mut children = Vec::with_capacity(list.len());
            for c in list.iter() {
                let (n, wv) = item(c)?;
                let id = *dim.by_name.get(&normalise(&n))?;
                let wt = match ids.get(&normalise(&n)) {
                    Some(_) => {
                        if wv.get("exact").is_some() {
                            return None;
                        }
                        let wt = weight_at(&wv, String::new).ok()?;
                        dim.elements[id as usize].parents.push((p, wt.clone()));
                        wt
                    }
                    None => old.get(&id)?.clone(),
                };
                children.push((id, wt));
            }
            dim.elements[p as usize].children = children;
        }
        if let Some(Value::Object(m)) = se {
            for n in &moved {
                if let Some((name, meta)) = m.iter().find(|(k, _)| normalise(k) == normalise(n)) {
                    dim.add_metadata(name, meta.as_object()?).ok()?;
                }
            }
        }
        for n in &moved {
            let id = ids[&normalise(n)];
            let e = &mut dim.elements[id as usize];
            e.name = collapse(n);
        }
    }
    Some(dim)
}

/// patch_dim's new elements under one total: a copy of `base` with them.
fn patch_children(base: &Dim, w: &Map<String, Value>, s: &Map<String, Value>, ledger_names: &Value) -> Option<Dim> {
    let (wc, sc) = (w.get("consolidations")?.as_object()?, s.get("consolidations")?.as_object()?);
    if wc.len() != sc.len() {
        return None;
    }
    let mut changed = None;
    for ((k1, v1), (k2, v2)) in wc.iter().zip(sc) {
        if k1 != k2 {
            return None;
        }
        if v1 != v2 {
            if changed.is_some() {
                return None;
            }
            changed = Some((k1, v1.as_array()?, v2.as_array()?));
        }
    }
    let (key, before, after) = changed?;
    let listed = ledger_names["dimensions"].as_array()?.iter().find(|d| d["name"].as_str().is_some_and(|x| normalise(x) == normalise(&base.name)))?["elements"].as_array()?.len();
    if listed != base.elements.len() {
        return None;
    }
    let parent = *base.by_name.get(&normalise(key))?;
    if base.elements[parent as usize].children.len() != before.len() || after.len() <= before.len() || after.len() - before.len() > 1000 {
        return None;
    }
    let item = |c: &Value| -> Option<(String, Value)> {
        match c {
            Value::String(n) => Some((n.clone(), json!(1))),
            Value::Array(x) if x.len() == 2 => Some((x[0].as_str()?.to_string(), x[1].clone())),
            _ => None,
        }
    };
    // The children it had, in order, each with its weight: kept as they were.
    let mut had: HashMap<String, (u32, W, &Value)> = HashMap::with_capacity(before.len());
    for (c, &(id, wt)) in before.iter().zip(&base.elements[parent as usize].children) {
        let (n, _) = item(c)?;
        if normalise(&base.elements[id as usize].name) != normalise(&n) || had.insert(normalise(&n), (id, wt, c)).is_some() {
            return None;
        }
    }
    let mut dim = base.copy();
    let mut children = Vec::with_capacity(after.len());
    let mut new = 0;
    for c in after {
        let (n, wv) = item(c)?;
        let k = normalise(&n);
        if let Some((id, wt, v)) = had.remove(&k) {
            if *v != *c {
                return None;
            }
            children.push((id, wt, false));
            continue;
        }
        if k.is_empty() || dim.by_name.contains_key(&k) || dim.elements.iter().any(|e| e.deleted && normalise(&e.name) == k) {
            return None; // taken: the parse says what is wrong
        }
        let id = dim.get_or_add(&n);
        let wt = match wv.get("exact") {
            Some(_) => return None,
            None => weight_at(&wv, String::new).ok()?,
        };
        children.push((id, wt, true));
        new += 1;
    }
    if !had.is_empty() || new != after.len() - before.len() {
        return None;
    }
    for &(c, wt, added) in &children {
        if added {
            dim.elements[c as usize].parents.push((parent, wt));
        }
    }
    dim.elements[parent as usize].children = children.into_iter().map(|(c, wt, _)| (c, wt)).collect();
    Some(dim)
}

/// parse_model_with after the dimensions: `kept` names (normalised) dimensions already in the
/// ledger's order, which it does not renumber.
fn finish_model(doc: &Value, fmt: u64, dims: Vec<Dim>, ledger_names: Option<&Value>, kept: &std::collections::HashSet<String>, base: Option<&Model>) -> Res<Model> {
    let t = std::time::Instant::now();
    let mut cubes = Vec::new();
    for spec in doc.get("cubes").and_then(|c| c.as_array()).map(|a| a.as_slice()).unwrap_or(&[]) {
        if fmt > 0 {
            check_keys(&spec, &CUBE_KEYS, &spec_label("Cube", &spec))?;
        }
        let cname = py_str(&spec["name"]);
        if is_system_name(&cname) {
            return Err(model_err(format!("Cube '{cname}' starts with '{SYSTEM_PREFIX}', which is reserved for the names niisa generates."),
                                 vec![], Some(RESERVED_SUGGESTION)));
        }
        if cubes.iter().any(|c: &Cube| normalise(&c.name) == normalise(&cname)) {
            return Err(model_err(format!("Cube '{cname}' is defined twice."), vec![], None));
        }
        if let Some(kind) = spec.get("kind").map(py_str).filter(|k| k != "model") {
            return Err(model_err(format!("Cube '{cname}' declares kind '{kind}', but only model cubes can be declared."), vec!["model".into()],
                                 Some("Attribute cubes are generated from a dimension's 'attributes'; system cubes belong to the engine. Leave kind out, or set it to 'model'.")));
        }
        let mut cdims = Vec::new();
        for dn in spec.get("dimensions").and_then(|d| d.as_array()).map(|a| a.as_slice()).unwrap_or(&[]) {
            let dn = py_str(&dn);
            let cube_deleted = spec.get("deleted") == Some(&json!(true));
            match dims.iter().position(|d| normalise(&d.name) == normalise(&dn) && (!d.deleted || cube_deleted)) {
                Some(i) => cdims.push(i),
                None => {
                    let names: Vec<String> = dims.iter().filter(|d| !d.deleted).map(|d| d.name.clone()).collect();
                    let mut opts = closest(&dn, &names, 5);
                    if opts.is_empty() {
                        opts = names;
                    }
                    return Err(model_err(format!("Cube '{cname}' uses unknown dimension '{dn}'."), opts, Some("Define the dimension first or fix the name.")));
                }
            }
        }
        let (rules_text, rule_descriptions) = rule_specs(spec.get("rules"), &cname, fmt)?;
        // The Cube constructor's checks: type dimensions, then the default type.
        let cube_dim_names: Vec<String> = cdims.iter().map(|&d| dims[d].name.clone()).collect();
        let mut type_dims = Vec::new();
        for t in spec.get("type_dimensions").and_then(|t| t.as_array()).map(|a| a.as_slice()).unwrap_or(&[]) {
            let tn = py_str(&t);
            match cdims.iter().rposition(|&d| normalise(&dims[d].name) == normalise(&tn)) {
                Some(p) => type_dims.push(p),
                None => return Err(model_err(format!("Cube '{cname}' has no dimension '{tn}'."), cube_dim_names, Some("Use one of the cube's dimensions."))),
            }
        }
        let default_type = match spec.get("default_type").filter(|v| !v.is_null()) {
            None => FIXED2,
            Some(v) => parse_type(&py_str(v))?,
        };
        if default_type.float {
            return Err(model_err(
                format!("Cube '{cname}' has default type {}, but a cube's default type must be fixed.", default_type.name()),
                ["fixed(0)", "fixed(2)", "fixed(6)"].map(String::from).to_vec(),
                Some("Give the cube a fixed default such as fixed(6), and type ratio elements float individually.")));
        }
        let default_format = match spec.get("default_format").filter(|f| !f.is_null()) {
            Some(f) => {
                checked_format(f, &format!("Cube '{cname}'"))?;
                f.as_str().map(String::from)
            }
            None => None,
        };
        let order = cube_order(&cname, &cube_dim_names, spec.get("order"))?;
        let added_at = cube_added_at(&cname, &cdims, &dims, spec.get("added_at"))?;
        let removed_at = cube_removed_at(&cname, spec.get("removed_at"))?;
        cubes.push(Cube { kind: "model", of: None, source: None, name: cname, description: spec.get("description").map(py_str).unwrap_or_default(), dims: cdims, type_dims,
                          default_type, default_format, rules_text, rule_descriptions, rules: vec![], deleted: spec.get("deleted").is_some_and(|d| d.as_bool() == Some(true)), order, added_at, removed_at });
    }
    let links = parse_links(doc.get("links"), &dims, &mut cubes)?;
    let mut dims = dims;
    let attr_data = attribute_cubes(&mut dims, &mut cubes)?;
    crate::structure::phase("parse cubes", t);
    let t = std::time::Instant::now();
    let (dims, cubes, attr_data) = match ledger_names {
        Some(l) => ledger::apply(dims, cubes, attr_data, l, kept),
        None => (dims, cubes, attr_data),
    };
    // parse_model_from: the same values as the base's, which lists them as its document's parse
    // put them in order (by the ids before the ledger's), as a full parse here does; the first
    // element with an alias value takes it (alias_maps).
    let attr_data = match base {
        Some(b) if b.attr_data.len() == attr_data.len() && b.attr_data.iter().zip(&attr_data).all(|(x, y)| x.0 == y.0 && x.1.len() == y.1.len()) => b.attr_data.clone(),
        _ => attr_data,
    };
    let mut model = Model { name: doc.get("name").map(py_str).unwrap_or_else(|| "model".into()),
                            description: doc.get("description").map(py_str).unwrap_or_default(), dims, cubes, attr_data, subsets: vec![],
                            settings: model_settings(doc.get("settings"))?, format: fmt, rule_subsets: Default::default(), links, grants: Vec::new(), rights_rules: Vec::new() };
    // Model.validate: totals cannot be text; text and float elements may not be summed.
    for dim in &model.dims {
        for el in &dim.elements {
            if !el.children.is_empty() && el.ntype.is_some_and(|t| t.text) {
                return Err(model_err(
                    format!("Consolidated element '{}' in '{}' has type text, but totals cannot hold text.", el.name, dim.name),
                    ["fixed(2)", "float"].map(String::from).to_vec(),
                    Some("Give text only to leaf elements, such as a Comment measure; leave the total untyped or give it a numeric type.")));
            }
            for &(c, w) in &el.children {
                let child = &dim.elements[c as usize];
                let wtext = if w.d == 1 { w.n.to_string() } else { format!("{}", fraction_repr(w)) };
                if !w.is_zero() && child.ntype.is_some_and(|t| t.text) {
                    return Err(model_err(
                        format!("Text element '{}' sits under '{}' in '{}' with weight {wtext}.", child.name, el.name, dim.name), vec![],
                        Some("Text does not add up. Give it weight 0 (prefix '~') or take it out of the hierarchy.")));
                }
                if !w.is_zero() && child.ntype.is_some_and(|t| t.float) {
                    return Err(model_err(
                        format!("Float element '{}' sits under '{}' in '{}' with weight {wtext}.", child.name, el.name, dim.name), vec![],
                        Some("Ratios and other float measures cannot be summed. Give it weight 0 (prefix '~') or take it out of the hierarchy, and define its totals with an all_levels rule.")));
                }
            }
        }
    }
    crate::structure::phase("parse ledger", t);
    let t = std::time::Instant::now();
    model.subsets = define_subsets(&model, doc)?;  // before the rules: a format 1 target can name a subset
    model.grants = check_grants(&model, doc)?; // security step 1a: after the subsets, which grants can name
    crate::structure::phase("parse subsets", t);
    let t = std::time::Instant::now();
    // Names in rules match aliases too, as in the reference (Dimension.resolve).
    for (di, aliases) in alias_maps(&model).into_iter().enumerate() {
        model.dims[di].aliases = aliases;
    }
    // A cube whose rules stet gets a companion for the inputs under them (4b.2c; Model.compile_rules).
    for ci in 0..model.cubes.len() {
        if model.cubes[ci].kind == "model" && model.cubes[ci].rules_text.iter().any(|t| text_stets(t, fmt)) {
            let cube = &model.cubes[ci];
            let name = input_cube_name(&cube.name);
            if model.cubes.iter().any(|x| normalise(&x.name) == normalise(&name)) {
                return Err(model_err(format!("Cube '{}' has rules that stet, whose inputs niisa keeps in '{name}', but the model already has that name.", cube.name),
                                     vec![], Some(RESERVED_SUGGESTION)));
            }
            let companion = Cube { kind: "input", of: Some(ci), source: None, name, description: format!("The inputs under the rule cells of {} that stet.", cube.name),
                                   dims: cube.dims.clone(), type_dims: cube.type_dims.clone(), default_type: cube.default_type, default_format: cube.default_format.clone(),
                                   rules_text: vec![], rule_descriptions: vec![], deleted: false, rules: vec![], order: vec![],
                                   added_at: cube.added_at.clone(), removed_at: cube.removed_at.clone() }; // its cells move with the cube's (restructure_cube add, remove)
            model.cubes.push(companion);
        }
    }
    for ci in 0..model.cubes.len() {
        let mut rules = Vec::new();
        let descriptions = model.cubes[ci].rule_descriptions.clone();
        for (text, description) in model.cubes[ci].rules_text.clone().iter().zip(descriptions) {
            let mut rule = compile_rule(&model, ci, text, fmt)?;
            rule.description = description;
            if rules.iter().any(|r: &Rule| r.name == rule.name) {
                return Err(rule_err(format!("Cube '{}' has two rules named '{}'.", model.cubes[ci].name, rule.name), vec![],
                                    Some("Give every rule a unique name.")));
            }
            rules.push(rule);
        }
        check_cycles(&model, ci, &rules)?;
        model.cubes[ci].rules = rules;
    }
    check_model_cycles(&model)?;
    model.rights_rules = check_rights_rules(&model, doc)?; // security step 4a: compiled as rules of their cubes
    crate::structure::phase("parse rules", t);
    Ok(model)
}

// ----- rights rules (rights_rules.py) ----------------------------------------------------------

const RIGHTS_KEYS: [&str; 5] = ["role", "cube", "slice", "rule", "deciders"];
const RIGHT_CODES: [(&str, &str); 3] = [("none", "1"), ("read", "2"), ("write", "3")];
const MAX_COMBINATIONS: usize = 1_000_000;
const RIGHTS_EXAMPLE: &str = r#"Write "rights": [{"role": "Planners", "cube": "Finance", "rule": "if(Status![Closed] = 1, \"read\", \"write\")"}]."#;
const RESULT_HELP: &str = r#"Give "none", "read" or "write", or if(<condition>, <right>, <right>)."#;

/// rights_rules.py RightsRule: a role's highest right on each cell of a cube, as a rule.
#[allow(dead_code)] // read from step 4b
pub(crate) struct RightsRule {
    pub role: String,
    pub cube: usize,
    /// (position in the cube, the elements it covers: the one named and everything under it).
    pub slice: Vec<(usize, std::sync::Arc<Vec<bool>>)>,
    pub text: String,
    rule: Rule,
    /// Positions of the cube the rule varies over, in order.
    pub depends: Vec<usize>,
    pub deciders: Vec<String>,
    /// The slice as describe_model shows it: (dimension, element), names as the model has them.
    pub slice_names: Vec<(String, String)>,
}

/// rights_rules.py _as_rights: a rule error's words for a rights rule.
fn as_rights(text: &str, what: &str) -> String {
    let lower = format!("{}{}", what[..1].to_lowercase(), &what[1..]);
    text.replace("In rule 'rights',", &format!("In {lower},")).replace("rule 'rights'", &lower).replace("Rule 'rights'", what)
}

/// rights_rules.py rights_results: the results, right names, as numbers; any other result refused.
fn rights_results(node: Node, what: &str) -> Res<Node> {
    let codes = || RIGHT_CODES.iter().map(|c| c.0.to_string()).collect::<Vec<_>>();
    match node {
        Node::Text(t) => match RIGHT_CODES.iter().find(|c| c.0 == t.trim().to_lowercase()) {
            Some(c) => Ok(Node::Num(c.1.to_string())),
            None => Err(rule_err(format!("{what} gives \"{t}\", which is not a right: none, read or write."), codes(), Some(RESULT_HELP))),
        },
        Node::Call(f, a) if f == "if" && a.len() == 3 => {
            let mut a = a.into_iter();
            let (c, x, y) = (a.next().unwrap(), a.next().unwrap(), a.next().unwrap());
            Ok(Node::Call(f, vec![c, rights_results(x, what)?, rights_results(y, what)?]))
        }
        _ => Err(rule_err(format!("{what} gives something that is not a right by name."), codes(), Some(RESULT_HELP))),
    }
}

/// rights_rules.py depends_on: the cube positions a rule's value can vary over.
fn depends_on(model: &Model, rule: &Rule) -> Vec<usize> {
    fn walk(n: &Node, found: &mut std::collections::BTreeSet<usize>) {
        match n {
            Node::Element { pos, eid: None, .. } | Node::Parent { pos, .. } => {
                found.insert(*pos);
            }
            Node::Bin(_, l, r) => {
                walk(l, found);
                walk(r, found);
            }
            Node::Neg(x) | Node::Lookup(x, _) | Node::DateCall(x) => walk(x, found),
            Node::Call(_, a) => a.iter().for_each(|x| walk(x, found)),
            _ => {}
        }
    }
    let mut found = std::collections::BTreeSet::new();
    for r in &rule.refs {
        found.extend(r.shared.iter().map(|&(_, rp)| rp));
        if r.cube_name.is_none() && r.held == 0 {
            // This cube's own cell: every position it does not name follows the cell.
            found.extend((0..model.cubes[r.cube].dims.len()).filter(|p| !r.overrides.iter().any(|o| o.0 == *p)));
        }
        for n in r.lookup_nodes.iter().chain(r.lookups.iter().map(|l| &l.1)) {
            walk(n, &mut found);
        }
    }
    walk(&rule.expr, &mut found);
    found.into_iter().collect()
}

/// rights_rules.py check_rights_rules: the model's rights rules, checked and compiled.
fn check_rights_rules(model: &Model, doc: &Value) -> Res<Vec<RightsRule>> {
    let Some(spec) = doc.get("rights").filter(|s| !s.is_null()) else { return Ok(Vec::new()) };
    let Some(list) = spec.as_array() else {
        return Err(model_err("The model document has \"rights\" that is not a list.", vec![], Some(RIGHTS_EXAMPLE)));
    };
    let mut out = Vec::new();
    let mut seen: HashMap<(String, String, Vec<(usize, u32)>), usize> = HashMap::new();
    for (k, r) in list.iter().enumerate() {
        let i = k + 1;
        let what = format!("Rights rule {i}");
        let Some(obj) = r.as_object() else {
            return Err(model_err(format!("{what} is not an object."), strings(&RIGHTS_KEYS), Some(RIGHTS_EXAMPLE)));
        };
        for key in obj.keys() {
            if !RIGHTS_KEYS.contains(&key.as_str()) {
                let mut opts = closest(key, &strings(&RIGHTS_KEYS), 5);
                if opts.is_empty() {
                    opts = strings(&RIGHTS_KEYS);
                }
                return Err(model_err(format!("{what} has an unknown key '{key}'."), opts, Some("Fix the key's name, or leave it out.")));
            }
        }
        let role = match obj.get("role").and_then(Value::as_str) {
            Some(x) if !x.trim().is_empty() => collapse(x),
            _ => return Err(model_err(format!("{what} has no role."), vec![],
                                      Some("Give the name of a role of the server's access store, such as \"role\": \"Planners\"."))),
        };
        let cname = match obj.get("cube").and_then(Value::as_str) {
            Some(x) if !x.trim().is_empty() => x.to_string(),
            _ => return Err(model_err(format!("{what} has no cube."), vec![], Some("Give the cube whose cells it covers, such as \"cube\": \"Finance\"."))),
        };
        let live: Vec<String> = model.cubes.iter().filter(|c| c.kind == "model" && !c.deleted).map(|c| c.name.clone()).collect();
        let Some(ci) = model.cubes.iter().position(|c| normalise(&c.name) == normalise(&cname) && c.kind == "model" && !c.deleted) else {
            let mut opts = closest(&cname, &live, 5);
            if opts.is_empty() {
                opts = live.into_iter().take(10).collect();
            }
            return Err(model_err(format!("{what} names cube '{cname}', which the model does not have."), opts, Some("Name one of the model's cubes.")));
        };
        let cube = &model.cubes[ci];
        let text = match obj.get("rule").and_then(Value::as_str) {
            Some(x) if !x.trim().is_empty() => collapse(x),
            _ => return Err(model_err(format!("{what} has no rule."), vec![],
                                      Some(r#"Give the right as a rule, such as "rule": "if(Status![Closed] = 1, \"read\", \"write\")"."#))),
        };
        let mut slice: Vec<(usize, std::sync::Arc<Vec<bool>>)> = Vec::new();
        let mut ids: Vec<(usize, u32)> = Vec::new();
        let mut slice_names: Vec<(String, String)> = Vec::new();
        if let Some(given) = obj.get("slice").filter(|g| !g.is_null()) {
            let Some(given) = given.as_object() else {
                return Err(model_err(format!("{what} has a slice that is not an object."), vec![], Some(r#"Write "slice": {"Version": "Actual"}."#)));
            };
            for (dname, ename) in given {
                let dnames: Vec<String> = cube.dims.iter().map(|&d| model.dims[d].name.clone()).collect();
                let Some(pos) = dnames.iter().position(|n| normalise(n) == normalise(dname)) else {
                    let mut opts = closest(dname, &dnames, 5);
                    if opts.is_empty() {
                        opts = dnames.clone();
                    }
                    return Err(model_err(format!("{what} slices on '{dname}', which is not a dimension of cube '{}'.", cube.name), opts,
                                         Some("Name one of the cube's dimensions.")));
                };
                let dim = &model.dims[cube.dims[pos]];
                if ids.iter().any(|x| x.0 == pos) {
                    return Err(model_err(format!("{what} slices on '{}' twice.", dim.name), vec![], Some("Name each dimension once.")));
                }
                let found = ename.as_str().map(normalise).and_then(|key| dim.by_name.get(&key).or_else(|| dim.aliases.get(&key)).copied())
                    .filter(|&e| !dim.elements[e as usize].deleted);
                let Some(e) = found else {
                    let shown = py_str(ename);
                    let names = dim.names();
                    let mut opts = closest(&shown, &names, 5);
                    if opts.is_empty() {
                        opts = names.into_iter().take(10).collect();
                    }
                    return Err(model_err(format!("{what} slices on '{shown}', which is not an element of '{}'.", dim.name), opts,
                                         Some("Use one of the closest matches above, or search_elements to find the right name.")));
                };
                slice.push((pos, dim.descendants(e)));
                ids.push((pos, e));
                slice_names.push((dim.name.clone(), dim.elements[e as usize].name.clone()));
            }
        }
        let deciders = match obj.get("deciders") {
            None => Vec::new(),
            Some(Value::Array(a)) if a.iter().all(|d| d.as_str().is_some_and(|x| !x.trim().is_empty())) => a.iter().map(|d| collapse(d.as_str().unwrap())).collect(),
            Some(_) => return Err(model_err(format!("{what} has deciders that is not a list of role names."), vec![], Some(r#"Write "deciders": ["Close managers"]."#))),
        };
        let rule = compile_rule_as(model, ci, &format!("rule rights for all: [] = {text}"), 1, Some(&what))
            .map_err(|e| model_err(as_rights(&e.problem, &what), e.options, e.suggestion.as_deref().map(|x| as_rights(x, &what)).as_deref()))?;
        let depends = depends_on(model, &rule);
        let combos: usize = depends.iter().map(|&p| model.dims[cube.dims[p]].elements.iter().filter(|e| !e.deleted).count()).product();
        if combos > MAX_COMBINATIONS {
            let named: Vec<String> = depends.iter().map(|&p| model.dims[cube.dims[p]].name.clone()).collect();
            return Err(model_err(format!("{what} varies over {}: {} combinations, more than {}.", named.join(", "), commas(combos), commas(MAX_COMBINATIONS)), named,
                                 Some("Read fewer dimensions in the rule, for example a status by month and version rather than by product.")));
        }
        ids.sort();
        let key = (normalise(&role), normalise(&cube.name), ids);
        if let Some(first) = seen.get(&key) {
            return Err(model_err(format!("Rights rules {first} and {i} give role '{role}' a rule on the same cells of cube '{}'.", cube.name), vec![],
                                 Some("Keep one rights rule for each role, cube and slice; combine them with if.")));
        }
        seen.insert(key, i);
        out.push(RightsRule { role, cube: ci, slice, text, rule, depends, deciders, slice_names });
    }
    Ok(out)
}

// ----- subsets (subsets.py) --------------------------------------------------------------------

const SUBSET_KEYS: [&str; 9] = ["description", "hierarchy", "text", "where", "data", "picklist", "sort", "scope", "owner"];
/// subsets.py SCOPES: who sees a subset (enforced from milestone 10).
const SCOPES: [&str; 2] = ["shared", "private"];
const HIERARCHY_KEYS: [&str; 7] = ["below", "above", "depth", "leaves", "totals", "level", "hierarchy"];
const TEXT_KEYS: [&str; 2] = ["regex", "on"];
const DATA_KEYS: [&str; 5] = ["cube", "cell", "top", "above", "below"];
const PICKLIST_KEYS: [&str; 2] = ["elements", "mode"];
const PICKLIST_MODES: [&str; 3] = ["only", "add_front", "add_end"];
const SORT_KEYS: [&str; 5] = ["by", "descending", "attribute", "cube", "cell"];
const SORT_BY: [&str; 4] = ["definition", "name", "attribute", "value"];

fn strings(xs: &[&str]) -> Vec<String> {
    xs.iter().map(|s| s.to_string()).collect()
}

/// closest(), or every candidate when none is close.
fn closest_or_all(name: &str, candidates: &[String]) -> Vec<String> {
    let opts = closest(name, candidates, 5);
    if opts.is_empty() { candidates.to_vec() } else { opts }
}

/// subsets.py _keys: an object with only the allowed keys.
fn spec_keys<'a>(spec: &'a Value, allowed: &[&str], what: &str, example: &str) -> Res<&'a Map<String, Value>> {
    let Some(m) = spec.as_object() else {
        return Err(model_err(format!("The {what} is {}, not an object.", py_repr(spec)), strings(allowed), Some(&format!("Write it like {example}."))));
    };
    for key in m.keys() {
        if !allowed.contains(&key.as_str()) {
            return Err(model_err(format!("The {what} has an unknown key '{key}'."), closest_or_all(key, &strings(allowed)),
                                 Some(&format!("Write it like {example}."))));
        }
    }
    Ok(m)
}

/// subsets.py _int: a whole number (not a bool or a float) of at least `low`.
fn spec_int(v: &Value, what: &str, low: u64) -> Res<u64> {
    match v.as_u64() {
        Some(x) if x >= low && !v.is_f64() => Ok(x),
        _ => Err(model_err(format!("The {what} is {}, not a whole number of at least {low}.", py_repr(v)), vec![],
                           Some(&format!("Give a whole number such as {}.", low.max(1))))),
    }
}

/// subsets.py _flag.
fn spec_flag(v: &Value, what: &str) -> Res<bool> {
    match v {
        Value::Bool(b) => Ok(*b),
        _ => Err(model_err(format!("The {what} is {}, not true or false.", py_repr(v)), strings(&["true", "false"]), Some("Give true or false."))),
    }
}

/// subsets.py _element: an element named (or aliased) in a definition. `aliases` are the
/// dimension's alias attribute values from the model document, as Dimension.has sees them.
fn spec_element(dim: &Dim, aliases: &HashMap<String, u32>, name: &Value, what: &str) -> Res<u32> {
    if let Value::String(s) = name {
        let key = normalise(s);
        if let Some(&e) = dim.by_name.get(&key).or_else(|| aliases.get(&key)) {
            return Ok(e);
        }
    }
    let shown = py_str(name);
    let names = dim.names();
    let mut opts = closest(&shown, &names, 5);
    if opts.is_empty() {
        opts = names.into_iter().take(10).collect();
    }
    Err(model_err(format!("The {what} names '{shown}', which is not an element of '{}'.", dim.name), opts,
                  Some("Use one of the closest matches above, or search_elements to find the right name.")))
}

/// subsets.py _attr_name: the index of the attribute a name (any JSON value) names.
fn attr_index(dim: &Dim, name: &Value) -> Option<usize> {
    let key = normalise(&py_str(name));
    dim.attributes.iter().position(|a| normalise(&a.0) == key && !dim.attr_deleted.contains(&key))
}

/// model.py default_name.
fn default_name(dim: &Dim) -> Option<String> {
    let e = match (dim.default, dim.hierarchies.first()) {
        (Some(d), _) => Some(d),
        (None, Some(h)) => Some(h.1),
        _ => {
            let roots = dim.roots();
            // the only element left: a deleted one (8b) keeps its id but cannot be named, so it
            // never counts (deleting a dimension's last attribute left #_Default naming it)
            let mut live = (0..dim.n() as u32).filter(|&e| !dim.elements[e as usize].deleted);
            if roots.len() == 1 { Some(roots[0]) } else { match (live.next(), live.next()) { (Some(e), None) => Some(e), _ => None } }
        }
    };
    e.map(|e| dim.elements[e as usize].name.clone())
}

/// subsets.py _data_cell: the cube and coordinate a data stage or value sort reads, with the
/// subset's dimension left open (-1 at its position).
fn data_cell(model: &Model, aliases: &[HashMap<String, u32>], di: usize, spec: &Map<String, Value>, what: &str) -> Res<(String, Vec<i64>)> {
    let dim = &model.dims[di];
    let cube_names: Vec<String> = model.cubes.iter().map(|c| c.name.clone()).collect();
    let Some(cv) = spec.get("cube") else {
        return Err(model_err(format!("The {what} names no cube."), cube_names,
                             Some(r#"Give "cube" and "cell", such as {"cube": "Finance", "cell": {"Account": "Revenue"}}."#)));
    };
    let cname = py_str(cv);
    let Some(ci) = model.cubes.iter().rposition(|c| normalise(&c.name) == normalise(&cname)) else {
        return Err(model_err(format!("The {what} reads cube '{cname}', which does not exist."), closest_or_all(&cname, &cube_names),
                             Some("Use one of the model's cubes.")));
    };
    let cube = &model.cubes[ci];
    let Some(pos) = cube.dims.iter().position(|&d| d == di) else {
        return Err(model_err(format!("The {what} reads cube '{}', which does not have dimension '{}'.", cube.name, dim.name),
                             model.cubes.iter().filter(|c| c.dims.contains(&di)).map(|c| c.name.clone()).collect(),
                             Some(&format!("Read a cube that has '{}', so each element has its own value.", dim.name))));
    };
    let dim_names: Vec<String> = cube.dims.iter().map(|&d| model.dims[d].name.clone()).collect();
    let empty = Value::Object(Map::new());
    let cell = spec.get("cell").unwrap_or(&empty);
    let Some(cell) = cell.as_object() else {
        return Err(model_err(format!("The cell of the {what} is {}, not an object of dimension to element.", py_repr(cell)), dim_names,
                             Some(r#"Give a cell like {"Account": "Revenue", "Time": "FY"}."#)));
    };
    let mut given: HashMap<usize, String> = HashMap::new();
    for (dname, ename) in cell {
        let key = normalise(dname);
        let Some(p) = cube.dims.iter().position(|&d| normalise(&model.dims[d].name) == key) else {
            return Err(model_err(format!("The cell of the {what} names dimension '{dname}', which cube '{}' does not have.", cube.name), dim_names,
                                 Some("Use the cube's dimensions.")));
        };
        if p == pos {
            return Err(model_err(format!("The cell of the {what} fixes '{}', the subset's own dimension.", dim.name), vec![],
                                 Some(&format!("Leave '{}' out of the cell: each element of the subset reads its own value.", dim.name))));
        }
        given.insert(p, py_str(ename));
    }
    let mut coord = Vec::new();
    for (p, &d) in cube.dims.iter().enumerate() {
        if p == pos {
            coord.push(-1);
            continue;
        }
        let dd = &model.dims[d];
        let Some(name) = given.get(&p).filter(|s| !s.is_empty()).cloned().or_else(|| default_name(dd)) else {
            return Err(model_err(format!("The cell of the {what} gives no element for '{}', which has no single top element.", dd.name),
                                 dd.names().into_iter().take(10).collect(), Some(&format!("Add \"{}\": \"<element>\" to the cell.", dd.name))));
        };
        coord.push(spec_element(dd, &aliases[d], &Value::String(name), &format!("cell of the {what}"))? as i64);
    }
    Ok((cube.name.clone(), coord))
}

/// subsets.py define_subset: check a definition and resolve its names, as subset_json gives it.
pub(crate) fn define_subset(model: &Model, aliases: &[HashMap<String, u32>], di: usize, name: &str, spec: &Value, standard: bool) -> Res<Value> {
    let dim = &model.dims[di];
    let where_ = format!("subset '{name}' of '{}'", dim.name);
    // subsets.py LIST_KEYS: a fixed list given without its picklist stage
    if let Some(key) = spec.as_object().and_then(|m| ["elements", "members", "list"].into_iter().find(|k| m.contains_key(*k))) {
        return Err(model_err(format!("The definition of {where_} has an unknown key '{key}': a fixed list of members is a picklist stage."),
                             strings(&["hierarchy", "text", "where", "data", "picklist", "sort"]),
                             Some(r#"Write it like {"picklist": {"elements": ["Jul-26", "Aug-26"], "mode": "only"}}."#)));
    }
    let spec = spec_keys(spec, &SUBSET_KEYS, &format!("definition of {where_}"), r#"{"hierarchy": {"below": "Group", "leaves": true}}"#)?;
    let mut out = json!({"name": name, "standard": standard, "description": spec.get("description").map(py_str).unwrap_or_default()});
    let written = Value::Object(spec.clone());
    let scope = spec.get("scope").cloned().unwrap_or(json!("shared"));
    if !scope.as_str().is_some_and(|x| SCOPES.contains(&x)) {
        return Err(model_err(format!("Subset '{name}' of '{}' has scope {}.", dim.name, py_repr(&scope)), strings(&SCOPES),
                             Some("Use shared (everyone sees it) or private (only its owner does).")));
    }
    if scope != "shared" {
        out["scope"] = scope;
    }
    match spec.get("owner") {
        None | Some(Value::Null) => {}
        Some(Value::String(o)) => out["owner"] = json!(o),
        Some(_) => return Err(model_err(format!("Subset '{name}' of '{}' has an owner that is not text.", dim.name), vec![],
                                        Some("Write the owner as a JSON string, or leave it out."))),
    }
    if !standard {
        out["spec"] = written;
    }

    if let Some(hv) = spec.get("hierarchy") {
        let what = format!("hierarchy stage of {where_}");
        let h = spec_keys(hv, &HIERARCHY_KEYS, &what, r#"{"below": "Group", "depth": 1}"#)?;
        if h.contains_key("below") && h.contains_key("above") {
            return Err(model_err(format!("The {what} gives both 'below' and 'above'."), strings(&["below", "above"]), Some("Give one of them.")));
        }
        let tops = dim.view_hierarchies();
        let mut root = None;
        if let Some(hn) = h.get("hierarchy") {
            let key = normalise(&py_str(hn));
            match tops.iter().find(|(k, _)| normalise(k) == key) {
                Some((_, r)) => root = Some(*r),
                None => {
                    return Err(model_err(format!("The {what} names hierarchy '{}', which '{}' does not have.", py_str(hn), dim.name),
                                         tops.iter().map(|t| t.0.clone()).collect(), Some("Use one of the dimension's hierarchies.")))
                }
            }
        }
        let (mut start, mut anchor) = ("all", None::<u32>);
        for key in ["below", "above"] {
            if let Some(v) = h.get(key) {
                let a = spec_element(dim, &aliases[di], v, &what)?;
                (start, anchor) = (key, Some(a));
                if root.is_some_and(|r| !dim.descendants(r)[a as usize]) {
                    return Err(model_err(format!("The {what} starts at '{}', which is not in hierarchy '{}'.", dim.elements[a as usize].name, py_str(&h["hierarchy"])),
                                         vec![], Some("Start at an element of that hierarchy, or leave 'hierarchy' out.")));
                }
            }
        }
        if start == "all" && root.is_some() {
            (start, anchor) = ("below", root);
        }
        let mut depth = None;
        if let Some(v) = h.get("depth") {
            depth = Some(spec_int(v, &format!("depth in the {what}"), 0)?);
            if start == "all" {
                return Err(model_err(format!("The {what} gives a depth but no element to count it from."), strings(&["below", "above", "hierarchy"]),
                                     Some(r#"Give "below" or "above" an element, or "hierarchy", with the depth."#)));
            }
        }
        let leaves = match h.get("leaves") { Some(v) => spec_flag(v, &format!("'leaves' in the {what}"))?, None => false };
        let totals = match h.get("totals") { Some(v) => spec_flag(v, &format!("'totals' in the {what}"))?, None => false };
        if leaves && totals {
            return Err(model_err(format!("The {what} asks for leaves only and totals only."), strings(&["leaves", "totals"]),
                                 Some("Give one of them, or neither for both.")));
        }
        let level = match h.get("level") { Some(v) => Some(spec_int(v, &format!("level in the {what}"), 0)?), None => None };
        out["hierarchy"] = json!({"start": start, "element": anchor, "depth": depth, "leaves": leaves, "totals": totals, "level": level,
                                  "root": if start == "above" { root } else { None }});
    }

    if let Some(tv) = spec.get("text") {
        let what = format!("text stage of {where_}");
        let t = spec_keys(tv, &TEXT_KEYS, &what, r#"{"regex": "^E0[1-3]$", "on": "Code"}"#)?;
        let Some(rx) = t.get("regex") else {
            return Err(model_err(format!("The {what} gives no regex."), strings(&TEXT_KEYS), Some(r#"Give "regex", such as {"regex": "^AU"}."#)));
        };
        let patterns: Vec<Value> = match rx { Value::Array(a) => a.clone(), other => vec![other.clone()] };
        if patterns.is_empty() || patterns.len() > crate::subsets::MAX_PATTERNS {
            return Err(model_err(format!("The {what} gives {} patterns; give 1 to {}.", patterns.len(), crate::subsets::MAX_PATTERNS), vec![],
                                 Some("Combine patterns with | inside one pattern, or use a where stage.")));
        }
        for p in &patterns {
            crate::subsets::check_pattern(p, &format!("the {what}")).map_err(|(problem, suggestion)| model_err(problem, vec![], Some(&suggestion)))?;
        }
        let on = t.get("on").cloned().unwrap_or_else(|| json!("name"));
        let mut aid = None;
        if normalise(&py_str(&on)) != "name" {
            let textual: Vec<String> =
                std::iter::once("name".to_string()).chain(dim.attributes.iter().filter(|a| a.1 != "numeric" && !dim.attr_deleted.contains(&normalise(&a.0))).map(|a| a.0.clone())).collect();
            let Some(a) = attr_index(dim, &on) else {
                return Err(model_err(format!("The {what} matches on '{}', which is neither 'name' nor an attribute of '{}'.", py_str(&on), dim.name), textual,
                                     Some("Match on the element name, or on an alias or text attribute.")));
            };
            if dim.attributes[a].1 == "numeric" {
                return Err(model_err(format!("The {what} matches on '{}', which is a numeric attribute.", dim.attributes[a].0), textual,
                                     Some("Match text on the name or an alias or text attribute; select numbers with a where stage.")));
            }
            aid = Some(a);
        }
        out["text"] = json!({"patterns": patterns, "attribute": aid});
    }

    if let Some(wv) = spec.get("where") {
        let kinds: Vec<(String, String)> = dim.attr_kinds();
        crate::api::parse_where(&dim.name, &kinds, wv).map_err(|(p, o, s)| model_err(p, o, Some(&s)))?;
        out["where"] = wv.clone();
    }

    if let Some(dv) = spec.get("data") {
        let what = format!("data stage of {where_}");
        let d = spec_keys(dv, &DATA_KEYS, &what, r#"{"cube": "Finance", "cell": {"Account": "Revenue"}, "top": 10}"#)?;
        let ops: Vec<&str> = ["top", "above", "below"].into_iter().filter(|k| d.contains_key(*k)).collect();
        if ops.len() != 1 {
            return Err(model_err(format!("The {what} gives {} of top, above and below.", if ops.is_empty() { "none".to_string() } else { ops.join(" and ") }),
                                 strings(&["top", "above", "below"]), Some("Give exactly one: top N (largest first), or above or below a value.")));
        }
        let (cube, coord) = data_cell(model, aliases, di, d, &what)?;
        let op = ops[0];
        let value = if op == "top" {
            json!(spec_int(&d["top"], &format!("top in the {what}"), 1)?)
        } else {
            let v = &d[op];
            let parsed = match v {
                Value::Bool(_) => None,
                other => match crate::dec::Dec::parse(&py_str(other)) {
                    Some(crate::dec::Parsed::Finite(x)) => Some(x),
                    _ => None,
                },
            };
            match parsed {
                Some(x) => json!(x.to_py_string()),
                None => {
                    return Err(model_err(format!("The value '{op}' in the {what} is {}, not a number.", py_repr(v)), vec![],
                                         Some(r#"Give a number such as 1000 or "1000.50"."#)))
                }
            }
        };
        out["data"] = json!({"cube": cube, "cell": coord, "op": op, "value": value});
    }

    if let Some(pv) = spec.get("picklist") {
        let what = format!("picklist of {where_}");
        let p = spec_keys(pv, &PICKLIST_KEYS, &what, r#"{"elements": ["AU01", "NZ01"], "mode": "only"}"#)?;
        let elements = match p.get("elements") {
            Some(Value::Array(a)) if !a.is_empty() => a,
            _ => return Err(model_err(format!("The {what} gives no list of elements."), vec![], Some(r#"Give "elements", such as ["AU01", "NZ01"]."#))),
        };
        let mode_v = p.get("mode").cloned().unwrap_or_else(|| json!("only"));
        let mode = match &mode_v {
            Value::String(m) if PICKLIST_MODES.contains(&m.as_str()) => m.clone(),
            _ => {
                return Err(model_err(format!("The {what} has mode {}.", py_repr(&mode_v)), strings(&PICKLIST_MODES),
                                     Some("Use only (keep these, in this order), add_front or add_end (add them before or after the rest).")))
            }
        };
        let mut ids: Vec<u32> = Vec::new();
        for e in elements {
            let id = spec_element(dim, &aliases[di], e, &what)?;
            if ids.contains(&id) {
                return Err(model_err(format!("The {what} lists '{}' twice.", dim.elements[id as usize].name), vec![], Some("List each element once.")));
            }
            ids.push(id);
        }
        out["picklist"] = json!({"elements": ids, "mode": mode});
    }

    if let Some(sv) = spec.get("sort") {
        let what = format!("sort of {where_}");
        let o = spec_keys(sv, &SORT_KEYS, &what, r#"{"by": "name", "descending": true}"#)?;
        let by_v = o.get("by").cloned().unwrap_or_else(|| json!("definition"));
        let by = match &by_v {
            Value::String(b) if SORT_BY.contains(&b.as_str()) => b.clone(),
            _ => {
                return Err(model_err(format!("The {what} sorts by {}.", py_repr(&by_v)), strings(&SORT_BY),
                                     Some("Sort by definition (the dimension's order), name, attribute or value.")))
            }
        };
        let allowed: &[&str] = match by.as_str() {
            "attribute" => &["attribute"],
            "value" => &["cube", "cell"],
            _ => &[],
        };
        for key in ["attribute", "cube", "cell"] {
            if o.contains_key(key) && !allowed.contains(&key) {
                let mut opts = strings(&["by", "descending"]);
                opts.extend(strings(allowed));
                return Err(model_err(format!("The {what} sorts by {by}, which takes no '{key}'."), opts,
                                     Some(&format!("Remove '{key}', or sort by {}.", if key == "attribute" { "attribute" } else { "value" }))));
            }
        }
        let descending = match o.get("descending") { Some(v) => spec_flag(v, &format!("'descending' in the {what}"))?, None => false };
        let mut aid = None;
        let mut cell = None;
        if by == "attribute" {
            match attr_index(dim, o.get("attribute").unwrap_or(&json!(""))) {
                Some(a) => aid = Some(a),
                None => {
                    return Err(model_err(format!("The {what} sorts by attribute '{}', which '{}' does not have.",
                                                 o.get("attribute").map(py_str).unwrap_or_else(|| "None".into()), dim.name),
                                         dim.live_attributes(),
                                         Some("Give \"attribute\" as one of the dimension's attributes.")))
                }
            }
        }
        if by == "value" {
            cell = Some(data_cell(model, aliases, di, o, &what)?);
        }
        out["sort"] = json!({"by": by, "descending": descending, "attribute": aid, "cube": cell.as_ref().map(|c| c.0.clone()), "cell": cell.map(|c| c.1)});
    }
    Ok(out)
}

/// subsets.py levels: each element's level, counted from the leaves (0 for a leaf).
fn levels(dim: &Dim) -> Vec<u64> {
    fn level(dim: &Dim, e: u32, memo: &mut Vec<Option<u64>>) -> u64 {
        if let Some(l) = memo[e as usize] {
            return l;
        }
        let children = &dim.elements[e as usize].children;
        let l = if children.is_empty() { 0 } else { 1 + children.iter().map(|c| level(dim, c.0, memo)).max().unwrap() };
        memo[e as usize] = Some(l);
        l
    }
    let mut memo = vec![None; dim.n()];
    (0..dim.n() as u32).map(|e| level(dim, e, &mut memo)).collect()
}

/// subsets.py standard_specs: the standard subsets every dimension has, as definitions.
fn standard_specs(dim: &Dim) -> Vec<(String, Value)> {
    let p = SYSTEM_PREFIX;
    let mut specs = vec![(format!("{p}All"), json!({})), (format!("{p}Leaves"), json!({"hierarchy": {"leaves": true}})),
                         (format!("{p}Totals"), json!({"hierarchy": {"totals": true}}))];
    let mut seen = Vec::new();
    for (_, root) in dim.view_hierarchies() {
        if !seen.contains(&root) {
            seen.push(root);
            let name = &dim.elements[root as usize].name;
            specs.push((format!("{p}{name} tree"), json!({"hierarchy": {"below": name}})));
        }
    }
    for n in 0..=levels(dim).into_iter().max().unwrap_or(0) {
        specs.push((format!("{p}Level {n}"), json!({"hierarchy": {"level": n}})));
    }
    if let Some(d) = default_name(dim) {
        specs.push((format!("{p}Default"), json!({"picklist": {"elements": [d]}})));
    }
    specs
}

/// subsets.py define_subsets, for every dimension (attribute dimensions too): the standard
/// subsets, then the model's own from the dimension's "subsets".
/// Per dimension, its alias values (model.py set_aliases): the first element with a value wins.
fn alias_maps(model: &Model) -> Vec<HashMap<String, u32>> {
    let mut aliases: Vec<HashMap<String, u32>> = vec![HashMap::new(); model.dims.len()];
    for (ci, values) in &model.attr_data {
        let di = model.cubes[*ci].dims[0];
        for (coord, v) in values {
            if let AttrVal::Text(t) = v {
                if model.dims[di].attributes[coord[1] as usize].1 == "alias" {
                    aliases[di].entry(normalise(t)).or_insert(coord[0]);
                }
            }
        }
    }
    aliases
}

fn define_subsets(model: &Model, doc: &Value) -> Res<Vec<Vec<Value>>> {
    // Names in definitions resolve through the model document's alias values (model.py set_aliases).
    let aliases = alias_maps(model);
    let mut specs: HashMap<String, Value> = HashMap::new();
    for d in doc.get("dimensions").and_then(|d| d.as_array()).map(|a| a.as_slice()).unwrap_or(&[]) {
        specs.insert(normalise(&py_str(&d["name"])), d.get("subsets").cloned().unwrap_or(Value::Null));
    }
    let mut out = Vec::new();
    for di in 0..model.dims.len() {
        let dim = &model.dims[di];
        let standard = standard_specs(dim);
        let mut subsets: Vec<Value> = Vec::new();
        for (name, spec) in &standard {
            subsets.push(define_subset(model, &aliases, di, name, spec, true)?);
        }
        let own = specs.get(&normalise(&dim.name));
        if crate::api::truthy(own) {
            let Some(own) = own.unwrap().as_object() else {
                return Err(model_err(format!("Dimension '{}' has 'subsets' that is not an object of subset name to definition.", dim.name), vec![],
                                     Some(r#"Write "subsets": {"Reporting Entities": {"hierarchy": {"below": "Group", "leaves": true}}}."#)));
            };
            for (name, spec) in own {
                let name = collapse(name);
                if name.is_empty() {
                    return Err(model_err(format!("Dimension '{}' has a subset with an empty name.", dim.name), vec![], Some("Give every subset a name.")));
                }
                if is_system_name(&name) && !crate::subsets::private_key_ok(&name, spec) {
                    return Err(model_err(format!("Subset '{name}' of '{}' starts with '{SYSTEM_PREFIX}', which is reserved for the standard subsets.", dim.name),
                                         standard.iter().map(|s| s.0.clone()).collect(),
                                         Some(&format!("Choose a name that does not start with '{SYSTEM_PREFIX}'; the standard subsets are generated for you."))));
                }
                if subsets.iter().any(|s| normalise(s["name"].as_str().unwrap_or("")) == normalise(&name)) {
                    return Err(model_err(format!("Dimension '{}' defines subset '{name}' twice.", dim.name), vec![], Some("Give each subset its own name.")));
                }
                subsets.push(define_subset(model, &aliases, di, &name, spec, false)?);
            }
        }
        out.push(subsets);
    }
    Ok(out)
}

/// grants.py RIGHTS and GRANT_KEYS (security step 1a).
pub(crate) const GRANT_RIGHTS: [&str; 3] = ["none", "read", "write"];
/// Step 5a/5b: a role's right on a dimension itself; and on an attribute.
pub(crate) const DIMENSION_RIGHTS: [&str; 3] = ["none", "read", "maintain"];
pub(crate) const ATTRIBUTE_RIGHTS: [&str; 2] = ["none", "read"];
const GRANT_KEYS: [&str; 5] = ["role", "element", "subset", "attribute", "right"];
const GRANT_EXAMPLE: &str = r#"Write "grants": [{"role": "APAC planners", "element": "APAC", "right": "write"}]."#;

/// grants.py check_grants: every dimension's grants, checked, each as {"role", "element" or
/// "subset", "right"} with the element's or subset's name as the model has it.
fn check_grants(model: &Model, doc: &Value) -> Res<Vec<Vec<Value>>> {
    let mut specs: HashMap<String, &Value> = HashMap::new();
    for d in doc.get("dimensions").and_then(|d| d.as_array()).map(|a| a.as_slice()).unwrap_or(&[]) {
        if let Some(g) = d.get("grants").filter(|g| !g.is_null()) {
            specs.insert(normalise(&py_str(&d["name"])), g);
        }
    }
    let mut out = vec![Vec::new(); model.dims.len()];
    if specs.is_empty() {
        return Ok(out);
    }
    let aliases = alias_maps(model);
    for di in 0..model.dims.len() {
        let dim = &model.dims[di];
        let Some(spec) = specs.get(&normalise(&dim.name)) else { continue };
        let Some(list) = spec.as_array() else {
            return Err(model_err(format!("Dimension '{}' has \"grants\" that is not a list.", dim.name), vec![], Some(GRANT_EXAMPLE)));
        };
        let mut seen: HashMap<(String, &str, String), usize> = HashMap::new();
        for (k, g) in list.iter().enumerate() {
            let i = k + 1;
            let what = format!("Grant {i} of '{}'", dim.name);
            let Some(obj) = g.as_object() else {
                return Err(model_err(format!("{what} is not an object."), strings(&GRANT_KEYS), Some(GRANT_EXAMPLE)));
            };
            for key in obj.keys() {
                if !GRANT_KEYS.contains(&key.as_str()) {
                    let mut opts = closest(key, &strings(&GRANT_KEYS), 5);
                    if opts.is_empty() {
                        opts = strings(&GRANT_KEYS);
                    }
                    return Err(model_err(format!("{what} has an unknown key '{key}'."), opts, Some("Fix the key's name, or leave it out.")));
                }
            }
            let role = match obj.get("role").and_then(Value::as_str) {
                Some(r) if !r.trim().is_empty() => collapse(r),
                _ => return Err(model_err(format!("{what} has no role."), vec![],
                                          Some("Give the name of a role of the server's access store, such as \"role\": \"APAC planners\"."))),
            };
            let (has_e, has_s, has_a) = (obj.contains_key("element"), obj.contains_key("subset"), obj.contains_key("attribute"));
            if has_e as u8 + has_s as u8 + has_a as u8 > 1 {
                return Err(model_err(format!("{what} names more than one of an element, a subset and an attribute: give one of them, or none for a right on the dimension."),
                                     strings(&["element", "subset", "attribute"]), Some(GRANT_EXAMPLE)));
            }
            let whole = !has_e && !has_s && !has_a; // step 5a: a right on the dimension itself
            let right = match obj.get("right") {
                Some(Value::String(r)) if has_a && ATTRIBUTE_RIGHTS.contains(&r.as_str()) => r.clone(),
                other if has_a => return Err(model_err(format!("{what} is on an attribute and gives right {}, which is not one of none, read.", other.map_or("None".to_string(), py_repr)),
                                                       strings(&ATTRIBUTE_RIGHTS), Some("Give none (the attribute hidden) or read; writing attribute values follows the dimension."))),
                Some(Value::String(r)) if whole && DIMENSION_RIGHTS.contains(&r.as_str()) => r.clone(),
                other if whole => return Err(model_err(format!("{what} is on the dimension itself and gives right {}, which is not one of none, read, maintain.", other.map_or("None".to_string(), py_repr)),
                                                       strings(&DIMENSION_RIGHTS), Some("Give none (the dimension and its cubes hidden), read, or maintain (change its elements), or name an element or a subset."))),
                Some(Value::String(r)) if GRANT_RIGHTS.contains(&r.as_str()) => r.clone(),
                other => return Err(model_err(format!("{what} gives right {}, which is not one of none, read, write.", other.map_or("None".to_string(), py_repr)),
                                              strings(&GRANT_RIGHTS), Some("Give none (hidden), read or write."))),
            };
            let (kind, name) = if whole {
                ("dimension", String::new())
            } else if has_a {
                let given = py_str(&obj["attribute"]);
                let live: Vec<String> = dim.live_attributes();
                let Some(a) = live.iter().find(|a| normalise(a) == normalise(&given)).cloned() else {
                    let mut opts = closest(&given, &live, 5);
                    if opts.is_empty() {
                        opts = live.clone();
                    }
                    return Err(model_err(format!("{what} names attribute '{given}', which '{}' does not have.", dim.name), opts, Some("Name one of its attributes.")));
                };
                ("attribute", a)
            } else if has_e {
                let e = spec_element(dim, &aliases[di], &obj["element"], &format!("grant {i} of '{}'", dim.name))?;
                ("element", dim.elements[e as usize].name.clone())
            } else {
                let given = collapse(&py_str(&obj["subset"]));
                let shared: Vec<String> = model.subsets[di].iter().filter(|s| s.get("scope").is_none()).map(|s| s["name"].as_str().unwrap_or("").to_string()).collect();
                let Some(s) = model.subsets[di].iter().find(|s| normalise(s["name"].as_str().unwrap_or("")) == normalise(&given)) else {
                    let mut opts = closest(&given, &shared, 5);
                    if opts.is_empty() {
                        opts = shared.into_iter().take(10).collect();
                    }
                    return Err(model_err(format!("{what} names subset '{given}', which '{}' does not have.", dim.name), opts,
                                         Some("Name one of its subsets, or save the subset first.")));
                };
                let sname = s["name"].as_str().unwrap_or("").to_string();
                if s.get("scope").is_some() {
                    return Err(model_err(format!("{what} names subset '{sname}', which is private: a private subset cannot carry rights."), vec![],
                                         Some("Grant to an element, or to a shared subset.")));
                }
                if s.get("data").is_some_and(|d| !d.is_null()) {
                    return Err(model_err(format!("{what} names subset '{sname}', which has a data stage: a number changing must not change who can see what."), vec![],
                                         Some("Grant to an element, or to a subset without a data stage.")));
                }
                ("subset", sname)
            };
            let key = (normalise(&role), kind, normalise(&name));
            if let Some(first) = seen.get(&key) {
                let on = if whole { "the dimension itself".to_string() } else { format!("{kind} '{name}'") };
                return Err(model_err(format!("Dimension '{}' gives role '{role}' a right on {on} twice (grants {first} and {i}).", dim.name), vec![],
                                     Some("Keep one grant for each role and element or subset, and one on the dimension.")));
            }
            seen.insert(key, i);
            out[di].push(if whole { json!({"role": role, "right": right}) } else { json!({"role": role, kind: name, "right": right}) });
        }
    }
    Ok(out)
}

/// Python's str(Fraction): "n/d".
fn fraction_repr(w: W) -> String {
    format!("{}/{}", w.n, w.d)
}

// ----- rules -----------------------------------------------------------------------------------

#[derive(Clone, Debug)]
enum Node {
    Num(String),
    Ref(usize),
    Bin(char, Box<Node>, Box<Node>),
    Neg(Box<Node>),
    Call(String, Vec<Node>),
    /// A quoted name, resolved to an element by `typed` (rules.py Text).
    Text(String),
    /// An element as a value: the cell's own in dimension `pos` (eid None) or a named one (Elem).
    Element { name: String, pos: usize, eid: Option<u32> },
    /// stet (4b.2c; rules.py Stet).
    Stet,
    /// parent(Dim) (4b.3a; rules.py Parent): the parent of the cell's element at `pos`; or
    /// prev(Dim, n) / next(Dim, n) (4b.4), the element n before or after at the same level.
    Parent { name: String, pos: usize, func: &'static str, offset: u32 },
    /// A text read as an element of position `pos` of the rule's cube (rules.py Lookup).
    Lookup(Box<Node>, usize),
    /// A text read compared with a quoted text (rules.py TextIs).
    TextIs { r: usize, text: String, negate: bool },
    /// A text read as a date's day number (4b.3; rules.py DateOf): reference r, written date(...) or not.
    Date { r: usize, explicit: bool },
    /// date(<expression>) as parsed (rules.py DateCall).
    DateCall(Box<Node>),
    /// avgleaves / countleaves / lastleaf (rules.py Leaves): f "avg" | "count" | "last", the
    /// reference, and lastleaf's dimension position. Rules for totals only.
    Leaves { f: &'static str, r: usize, pos: Option<usize> },
}

/// Stands in a reference's items for a lookup (rules.py LOOKUP): LOOKUP followed by its index.
const LOOKUP: char = '\u{0}';
/// resolve_items marks a lookup's position with LOOKUP_MARK - its index until resolve_lookups.
const LOOKUP_MARK: u32 = u32::MAX - 1;

#[derive(Clone, Debug, Default)]
struct RefDef {
    cube_name: Option<String>,
    items: Vec<Item>,
    /// The text between the brackets, which format 1 reads against the cube's names.
    content: String,
    cube: usize,
    /// (position in the referenced cube, element), in the order the items resolve. In a format 1
    /// target, a subset item has element SUBSET and its members in `members`.
    overrides: Vec<(usize, u32)>,
    shared: Vec<(usize, usize)>,
    members: HashMap<usize, Vec<u32>>,
    /// input([X]) (4b.2c): 0 an ordinary reference; 1 as written in this cube, 2 naming another.
    held: u8,
    /// Lookups (4b.3a): as parsed, in the order of their placeholders, and once resolved by
    /// position in the referenced cube (a Node::Ref or Node::Parent).
    lookup_nodes: Vec<Node>,
    lookups: Vec<(usize, Node)>,
    /// attr(Dim, "Attribute") as written.
    attr_of: Option<(String, String)>,
    /// Read as text (a lookup, or a text comparison), not as a number.
    reads_text: bool,
    /// Read by avgleaves, countleaves or lastleaf: only the stored leaves under the cell.
    leaves: bool,
}

const SUBSET: u32 = u32::MAX;

struct Rule {
    name: String,
    level: String,
    text: String,
    refs: Vec<RefDef>,
    expr: Node,
    /// (position, cells), in the order the target's items are written.
    target: Vec<(usize, std::sync::Arc<Vec<bool>>)>,
    description: Option<String>,
    /// A rule with stet: its reference to its own cell in the cube's input companion (4b.2c).
    stet_ref: Option<usize>,
}

impl Rule {
    fn leaf_only(&self) -> bool {
        self.level == "leaf_only"
    }
}

/// Format 1's level words and the levels they stand for (rules.py LEVEL_WORDS).
const LEVEL_WORDS: [(&str, &str); 3] = [("leaves", "leaf_only"), ("totals", "totals_only"), ("all", "all_levels")];

fn functions(fmt: u64) -> Vec<(&'static str, usize, Option<usize>)> {
    crate::functions::callable(fmt).map(|f| (f.name, f.low, f.high)).collect()
}

#[derive(Clone, Debug, PartialEq)]
enum Tok {
    Ref(Option<String>, String),
    Num(String),
    Ident(String),
    Op(char),
    /// <=, >=, <> and != (4b.2).
    Op2(&'static str),
    Text(String),
}

/// Format 1's logical operators (rules.py KEYWORDS).
const KEYWORDS: [&str; 3] = ["and", "or", "not"];
const COMPARISONS: [&str; 6] = ["=", "<>", "<", "<=", ">", ">="];

fn tok_text(t: &Tok) -> String {
    match t {
        Tok::Ref(cube, c) => format!("({}, {})", cube.as_deref().map_or("None".to_string(), py_str_repr), py_str_repr(c)),
        Tok::Num(n) => decimal_text(n),
        Tok::Ident(s) => s.clone(),
        Tok::Op(c) => c.to_string(),
        Tok::Op2(s) => s.to_string(),
        Tok::Text(s) => s.clone(),
    }
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn tokenize(body: &str, rule: &str, fmt: u64) -> Res<Vec<Tok>> {
    let chars: Vec<char> = body.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    let find = |from: usize, ch: char| chars[from..].iter().position(|&c| c == ch).map(|p| p + from);
    while i < chars.len() {
        let ch = chars[i];
        if ch.is_whitespace() {
            i += 1;
            continue;
        }
        if ch == '"' {
            let end = find(i + 1, '"').ok_or_else(|| rule_err(format!("Rule '{rule}' has a '\"' with no closing '\"'."), vec![], Some("Close every name in quotes: \"CC1\".")))?;
            out.push(Tok::Text(chars[i + 1..end].iter().collect()));
            i = end + 1;
            continue;
        }
        if ch == '[' {
            let end = close_bracket(&chars, i, fmt).ok_or_else(|| rule_err(format!("Rule '{rule}' has a '[' with no closing ']'."), vec![], Some("Close every reference with ']'.")))?;
            out.push(Tok::Ref(None, chars[i + 1..end].iter().collect()));
            i = end + 1;
            continue;
        }
        if ch.is_ascii_digit() {
            let mut j = i;
            while j < chars.len() && chars[j].is_ascii_digit() {
                j += 1;
            }
            if j + 1 < chars.len() && chars[j] == '.' && chars[j + 1].is_ascii_digit() {
                j += 1;
                while j < chars.len() && chars[j].is_ascii_digit() {
                    j += 1;
                }
            }
            out.push(Tok::Num(chars[i..j].iter().collect()));
            i = j;
            continue;
        }
        // Only a cube name can start with '#' (the system prefix '#_'): #_Entity![...].
        let sharp = ch == '#' && i + 1 < chars.len() && (chars[i + 1].is_ascii_alphabetic() || chars[i + 1] == '_');
        if ch.is_ascii_alphabetic() || ch == '_' || sharp {
            let mut j = if sharp { i + 1 } else { i };
            while j < chars.len() && is_word(chars[j]) {
                j += 1;
            }
            let mut ident: String = chars[i..j].iter().collect();
            let mut k = j;
            while k < chars.len() && chars[k].is_whitespace() {
                k += 1;
            }
            // A cube name may have several words (Monthly Sales![...]): extend while words
            // follow, and keep the extension only if '!' comes after them.
            let (mut wj, mut wk, mut name) = (j, k, ident.clone());
            while wk < chars.len() && (chars[wk].is_ascii_alphabetic() || chars[wk] == '_') && wk > wj {
                let mut e = wk;
                while e < chars.len() && is_word(chars[e]) {
                    e += 1;
                }
                name = format!("{name} {}", chars[wk..e].iter().collect::<String>());
                wj = e;
                wk = e;
                while wk < chars.len() && chars[wk].is_whitespace() {
                    wk += 1;
                }
            }
            let bang = |at: usize| at < chars.len() && chars[at] == '!' && chars.get(at + 1) != Some(&'='); // not !=
            if wj > j && bang(wk) {
                if KEYWORDS.contains(&ident.to_lowercase().as_str()) {
                    // `and FX![Rate]`: the keyword, then the cube.
                    out.push(Tok::Ident(ident));
                    i = j;
                    continue;
                }
                ident = name;
                k = wk;
            }
            let j = if k == wk && wj > j { wj } else { j };
            if bang(k) {
                let mut m = k + 1;
                while m < chars.len() && chars[m].is_whitespace() {
                    m += 1;
                }
                if m >= chars.len() || chars[m] != '[' {
                    return Err(rule_err(format!("In rule '{rule}', '{ident}!' must be followed by a reference in brackets."), vec![],
                                        Some(&format!("Write {ident}![Element, Dim:Element]."))));
                }
                let start = find(j, '[').unwrap();
                let end = close_bracket(&chars, start, fmt).ok_or_else(|| rule_err(format!("Rule '{rule}' has a '[' with no closing ']'."), vec![], None))?;
                out.push(Tok::Ref(Some(ident), chars[start + 1..end].iter().collect()));
                i = end + 1;
            } else if sharp {
                return Err(unexpected_char(rule, '#', fmt));
            } else {
                out.push(Tok::Ident(ident));
                i = j;
            }
            continue;
        }
        let two: String = chars[i..(i + 2).min(chars.len())].iter().collect();
        if let Some(op) = ["<=", ">=", "<>", "!="].into_iter().find(|o| *o == two) {
            out.push(Tok::Op2(op));
            i += 2;
            continue;
        }
        if "+-*/(),=<>^".contains(ch) {
            out.push(Tok::Op(ch));
            i += 1;
            continue;
        }
        return Err(unexpected_char(rule, ch, fmt));
    }
    Ok(out)
}

fn unexpected_char(rule: &str, ch: char, fmt: u64) -> CompileError {
    let mut opts: Vec<String> = ["numbers", "[references]", "Cube![references]", "+", "-", "*"].map(String::from).to_vec();
    if fmt > 0 {
        opts.push("/".into());
    }
    opts.push("^".into());
    opts.extend(COMPARISONS.map(String::from));
    opts.push("!=".into());
    opts.extend(["(", ")", ","].map(String::from));
    opts.extend(functions(fmt).iter().map(|f| f.0.to_string()));
    rule_err(format!("Rule '{rule}' contains an unexpected character '{ch}'."), opts,
             Some("Element names with special characters go inside square brackets."))
}

struct Parser<'a> {
    toks: Vec<Tok>,
    pos: usize,
    rule: &'a str,
    refs: Vec<RefDef>,
    fmt: u64,
}

impl Parser<'_> {
    /// A reference, its lookups parsed and replaced by placeholders (rules.py _Parser.ref). The
    /// reference comes before its lookups' references, as rules.py _walk_refs lists them.
    fn make_ref(&mut self, cube: Option<String>, content: String, held: u8) -> Res<Node> {
        let at = self.refs.len();
        self.refs.push(RefDef::default());
        let (content, nodes) = split_lookups(self, &content)?;
        let items = parse_items(&content, self.rule)?;
        self.refs[at] = RefDef { cube_name: cube, items, content, held, lookup_nodes: nodes, ..Default::default() };
        Ok(Node::Ref(at))
    }

    fn dimension_words(&mut self, what: &str) -> Res<String> {
        let mut words = Vec::new();
        while let Some(Tok::Ident(w)) = self.peek() {
            words.push(w.clone());
            self.pos += 1;
        }
        if words.is_empty() {
            return Err(rule_err(format!("In rule '{}', {what} takes a dimension's name first.", self.rule), vec![],
                                Some("Write attr(Entity, \"Currency\") or parent(Region).")));
        }
        Ok(words.join(" "))
    }

    /// attr(Dim, "Attribute") and parent(Dim) (rules.py _Parser.attr_or_parent).
    fn attr_or_parent(&mut self, name: &str) -> Res<Node> {
        self.expect('(')?;
        let dim = self.dimension_words(name)?;
        if name == "parent" {
            self.expect(')')?;
            return Ok(Node::Parent { name: dim, pos: usize::MAX, func: "parent", offset: 1 });
        }
        if name == "prev" || name == "next" {
            let func = if name == "prev" { "prev" } else { "next" };
            let mut offset = 1u32;
            if self.peek() == Some(&Tok::Op(',')) {
                self.take()?;
                let t = self.take()?;
                let whole = match &t {
                    Tok::Num(n) => {
                        let (w, f) = n.split_once('.').unwrap_or((n.as_str(), ""));
                        f.chars().all(|c| c == '0').then(|| w.parse::<u32>().ok()).flatten().filter(|&x| x >= 1)
                    }
                    _ => None,
                };
                let Some(n) = whole else {
                    return Err(rule_err(format!("In rule '{}', {name} takes a whole number of steps of at least 1.", self.rule), vec![],
                                        Some(&format!("Write {name}({dim}) or {name}({dim}, 3)."))));
                };
                offset = n;
            }
            self.expect(')')?;
            return Ok(Node::Parent { name: dim, pos: usize::MAX, func, offset });
        }
        self.expect(',')?;
        let Tok::Text(attribute) = self.take()? else {
            return Err(rule_err(format!("In rule '{}', attr takes the attribute's name in quotes.", self.rule), vec![],
                                Some(&format!("Write attr({dim}, \"Currency\")."))));
        };
        self.expect(')')?;
        self.refs.push(RefDef { attr_of: Some((dim, attribute)), ..Default::default() });
        Ok(Node::Ref(self.refs.len() - 1))
    }

    /// date("13 Nov 2025") is that day's number; date(<text read>) reads one per cell (rules.py _Parser.date).
    fn date(&mut self) -> Res<Node> {
        self.expect('(')?;
        if let (Some(Tok::Text(text)), Some(Tok::Op(')'))) = (self.toks.get(self.pos).cloned(), self.toks.get(self.pos + 1)) {
            self.pos += 2;
            if crate::dates::ambiguous(&text) {
                return Err(rule_err(format!("In rule '{}', date(\"{text}\") is ambiguous: day and month order differ by country.", self.rule), vec![],
                                    Some(crate::dates::SUGGESTION)));
            }
            let Some(day) = crate::dates::serial(&text) else {
                return Err(rule_err(format!("In rule '{}', \"{text}\" is not a date.", self.rule), vec![], Some(crate::dates::SUGGESTION)));
            };
            return Ok(Node::Num(day.to_string()));
        }
        let arg = self.expr()?;
        self.expect(')')?;
        Ok(Node::DateCall(Box::new(arg)))
    }

    fn peek(&self) -> Option<&Tok> {
        self.toks.get(self.pos)
    }
    fn take(&mut self) -> Res<Tok> {
        let t = self.peek().cloned().ok_or_else(|| rule_err(format!("Rule '{}' ends unexpectedly.", self.rule), vec![], Some("Check for a missing operand or ')'.")))?;
        self.pos += 1;
        Ok(t)
    }
    fn expect(&mut self, op: char) -> Res<()> {
        let t = self.take()?;
        if t != Tok::Op(op) {
            return Err(rule_err(format!("Rule '{}' expected '{op}' but found '{}'.", self.rule, tok_text(&t)), vec![], None));
        }
        Ok(())
    }
    /// Loosest first: or, and, not, a comparison (one, not chained), + -, * /, unary minus, ^.
    fn expr(&mut self) -> Res<Node> {
        let mut node = self.conjunction()?;
        while self.keyword("or") {
            let right = self.conjunction()?;
            node = Node::Call("or".into(), vec![node, right]);
        }
        Ok(node)
    }
    fn keyword(&mut self, word: &str) -> bool {
        if matches!(self.peek(), Some(Tok::Ident(w)) if w.to_lowercase() == word) {
            self.pos += 1;
            return true;
        }
        false
    }
    fn conjunction(&mut self) -> Res<Node> {
        let mut node = self.negation()?;
        while self.keyword("and") {
            let right = self.negation()?;
            node = Node::Call("and".into(), vec![node, right]);
        }
        Ok(node)
    }
    fn comparison(t: Option<&Tok>) -> Option<&'static str> {
        match t {
            Some(Tok::Op('=')) => Some("="),
            Some(Tok::Op('<')) => Some("<"),
            Some(Tok::Op('>')) => Some(">"),
            Some(Tok::Op2(s)) => Some(s),
            _ => None,
        }
    }
    fn negation(&mut self) -> Res<Node> {
        if self.keyword("not") {
            return Ok(Node::Call("not".into(), vec![self.negation()?]));
        }
        let mut node = self.sum()?;
        if let Some(op) = Self::comparison(self.peek()) {
            self.pos += 1;
            let op = if op == "!=" { "<>" } else { op };
            let right = self.sum()?;
            node = Node::Call(op.into(), vec![node, right]);
            if let Some(after) = Self::comparison(self.peek()) {
                return Err(rule_err(format!("Rule '{}' chains comparisons ('{op}' then '{after}').", self.rule), vec![],
                                    Some("Join two comparisons with and: [A] < [B] and [B] < [C].")));
            }
        }
        Ok(node)
    }
    fn sum(&mut self) -> Res<Node> {
        let mut node = self.term()?;
        while matches!(self.peek(), Some(Tok::Op('+')) | Some(Tok::Op('-'))) {
            let Tok::Op(op) = self.take()? else { unreachable!() };
            let right = self.term()?;
            node = Node::Bin(op, Box::new(node), Box::new(right));
        }
        Ok(node)
    }
    fn term(&mut self) -> Res<Node> {
        let mut node = self.unary()?;
        while matches!(self.peek(), Some(Tok::Op('*')) | Some(Tok::Op('/'))) {
            let Tok::Op(op) = self.take()? else { unreachable!() };
            if op == '/' && self.fmt > 0 {
                let right = self.unary()?;
                node = Node::Call("safe_div".into(), vec![node, right]);
                continue;
            }
            if op == '/' {
                return Err(rule_err(format!("Rule '{}' uses plain division '/'.", self.rule), vec!["safe_div(numerator, denominator)".into()],
                                    Some("Use safe_div, which returns empty when the denominator is zero or empty instead of failing at read time.")));
            }
            let right = self.unary()?;
            node = Node::Bin('*', Box::new(node), Box::new(right));
        }
        Ok(node)
    }
    /// Unary minus binds looser than ^: -2 ^ 2 is -4, as in mathematics.
    fn unary(&mut self) -> Res<Node> {
        if self.peek() == Some(&Tok::Op('-')) {
            self.pos += 1;
            return Ok(Node::Neg(Box::new(self.unary()?)));
        }
        self.power()
    }
    fn power(&mut self) -> Res<Node> {
        let node = self.factor()?;
        if self.peek() == Some(&Tok::Op('^')) {
            self.pos += 1;
            let right = self.unary()?; // right to left: 2 ^ 3 ^ 2 is 2 ^ 9
            return Ok(Node::Call("^".into(), vec![node, right]));
        }
        Ok(node)
    }
    fn factor(&mut self) -> Res<Node> {
        match self.take()? {
            Tok::Num(n) => Ok(Node::Num(n)),
            Tok::Text(t) => Ok(Node::Text(t)),
            Tok::Ref(cube, content) => self.make_ref(cube, content, 0),
            Tok::Ident(name) if name.to_lowercase() == "stet" && self.peek() != Some(&Tok::Op('(')) => Ok(Node::Stet),
            Tok::Ident(name) if matches!(name.to_lowercase().as_str(), "attr" | "parent" | "prev" | "next") && self.peek() == Some(&Tok::Op('(')) => {
                self.attr_or_parent(&name.to_lowercase())
            }
            Tok::Ident(name) if name.to_lowercase() == "date" && self.peek() == Some(&Tok::Op('(')) => self.date(),
            Tok::Ident(name) if name.to_lowercase() == "input" && self.peek() == Some(&Tok::Op('(')) => {
                self.take()?;
                let Some(Tok::Ref(..)) = self.peek() else {
                    return Err(rule_err(format!("In rule '{}', input takes a reference, such as input([Sales]).", self.rule), vec![],
                                        Some("input([X]) reads the input held under a rule cell that stets.")));
                };
                let Tok::Ref(cube, content) = self.take()? else { unreachable!() };
                let held = if cube.is_some() { 2 } else { 1 };
                let node = self.make_ref(cube, content, held)?;
                self.expect(')')?;
                Ok(node)
            }
            Tok::Op('(') => {
                let node = self.expr()?;
                self.expect(')')?;
                Ok(node)
            }
            Tok::Ident(name) if KEYWORDS.contains(&name.to_lowercase().as_str()) => {
                Err(rule_err(format!("Rule '{}' has '{name}' where a number, reference or function was expected.", self.rule), vec![],
                             Some("and, or and not join conditions: [A] > 0 and not [B] > 0.")))
            }
            Tok::Ident(name) if self.peek() != Some(&Tok::Op('(')) => {
                // A dimension's name: the cell's element in it (Cost Centre = "CC1").
                let mut words = vec![name];
                while let Some(Tok::Ident(w)) = self.peek() {
                    if KEYWORDS.contains(&w.to_lowercase().as_str()) {
                        break;
                    }
                    words.push(w.clone());
                    self.pos += 1;
                }
                Ok(Node::Element { name: words.join(" "), pos: usize::MAX, eid: None })
            }
            Tok::Ident(name) => {
                let lower = name.to_lowercase();
                if lower == "safe_div" && self.fmt > 0 {
                    return Err(rule_err(format!("Rule '{}' calls safe_div, which format 1 writes as '/'.", self.rule), vec!["numerator / denominator".into()],
                                        Some("Write a / b: it gives empty when b is zero or empty.")));
                }
                let funcs = functions(self.fmt);
                let Some(&(_, low, high)) = funcs.iter().find(|f| f.0 == lower) else {
                    return Err(rule_err(format!("Rule '{}' calls unknown function '{name}'.", self.rule), funcs.iter().map(|f| f.0.to_string()).collect(),
                                        Some("Element names go inside square brackets, for example [Revenue].")));
                };
                self.expect('(')?;
                let mut args = vec![self.expr()?];
                while self.peek() == Some(&Tok::Op(',')) {
                    self.take()?;
                    args.push(self.expr()?);
                }
                self.expect(')')?;
                if args.len() < low || high.is_some_and(|h| args.len() > h) {
                    let expected = match high {
                        Some(h) if h == low => low.to_string(),
                        Some(h) => format!("{low} to {h}"),
                        None => format!("at least {low}"),
                    };
                    return Err(rule_err(format!("In rule '{}', {lower} takes {expected} arguments but got {}.", self.rule, args.len()), vec![], None));
                }
                Ok(Node::Call(lower, args))
            }
            t => Err(rule_err(format!("Rule '{}' has '{}' where a number, reference or function was expected.", self.rule, tok_text(&t)), vec![], None)),
        }
    }
}

/// A reference item: (dimension or None, name, names a subset).
type Item = (Option<String>, String, bool);

/// rules.py _parse_items: split at commas and at the first colon; format 1 regroups the items
/// against the referenced cube's names when it resolves them (group_items).
fn parse_items(content: &str, rule: &str) -> Res<Vec<Item>> {
    let mut items = Vec::new();
    if content.trim().is_empty() {
        return Ok(items); // Cube![] (4b.5)
    }
    for raw in content.split(',') {
        let text = raw.trim();
        if text.is_empty() {
            return Err(rule_err(format!("Rule '{rule}' has an empty item in reference [{content}]."), vec![], None));
        }
        match text.split_once(':') {
            Some((d, n)) => items.push((Some(d.trim().to_string()), n.trim().to_string(), false)),
            None => items.push((None, text.to_string(), false)),
        }
    }
    Ok(items)
}

/// rules.py _LOOKUP_START: after a dimension's colon, attr( or parent(, a reference [..], or
/// Cube![..].
fn lookup_starts(chars: &[char], at: usize) -> bool {
    let mut i = at;
    while i < chars.len() && chars[i].is_whitespace() {
        i += 1;
    }
    let rest: String = chars[i..].iter().collect();
    let lower = rest.to_lowercase();
    for word in ["attr", "parent", "prev", "next"] {
        if lower.starts_with(word) && lower[word.len()..].trim_start().starts_with('(') {
            return true;
        }
    }
    if chars.get(i) == Some(&'[') {
        return true;
    }
    // #?[A-Za-z_]\w*(\s+[A-Za-z_]\w*)*\s*!\s*\[
    if chars.get(i) == Some(&'#') {
        i += 1;
    }
    let mut words = 0;
    loop {
        if !(i < chars.len() && (chars[i].is_alphabetic() || chars[i] == '_')) {
            if words == 0 {
                return false;
            }
            break;
        }
        while i < chars.len() && is_word(chars[i]) {
            i += 1;
        }
        words += 1;
        let mut j = i;
        while j < chars.len() && chars[j].is_whitespace() {
            j += 1;
        }
        if j > i && j < chars.len() && (chars[j].is_alphabetic() || chars[j] == '_') {
            i = j;
            continue;
        }
        i = j;
        break;
    }
    if chars.get(i) != Some(&'!') {
        return false;
    }
    i += 1;
    while i < chars.len() && chars[i].is_whitespace() {
        i += 1;
    }
    chars.get(i) == Some(&'[')
}

/// rules.py _lookup_end: the index after the lookup starting at `start`.
fn lookup_end(chars: &[char], start: usize) -> Option<usize> {
    let mut depth = 0i32;
    let mut i = start;
    while i < chars.len() {
        let ch = chars[i];
        if ch == '"' {
            match chars[i + 1..].iter().position(|&c| c == '"') {
                Some(p) => i = i + 1 + p + 1,
                None => i = chars.len(),
            }
            continue;
        }
        if ch == '[' || ch == '(' {
            depth += 1;
        } else if ch == ']' || ch == ')' {
            depth -= 1;
            if depth == 0 {
                return Some(i + 1);
            }
        }
        i += 1;
    }
    None
}

/// rules.py _split_lookups: each lookup parsed as an expression (its references join the
/// parser's) and replaced by a placeholder.
fn split_lookups(p: &mut Parser<'_>, content: &str) -> Res<(String, Vec<Node>)> {
    let chars: Vec<char> = content.chars().collect();
    let mut out = String::new();
    let mut nodes = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        out.push(ch);
        i += 1;
        if ch != ':' || !lookup_starts(&chars, i) {
            continue;
        }
        let Some(end) = lookup_end(&chars, i) else {
            let rest: String = chars[i..].iter().collect();
            return Err(rule_err(format!("In rule '{}', the lookup '{}' is not closed.", p.rule, rest.trim()), vec![], Some("Close it with ')' or ']'.")));
        };
        let text: String = chars[i..end].iter().collect();
        let mut sub = Parser { toks: tokenize(&text, p.rule, p.fmt)?, pos: 0, rule: p.rule, refs: std::mem::take(&mut p.refs), fmt: p.fmt };
        let parsed = sub.expr();
        let extra = sub.peek().cloned();
        p.refs = std::mem::take(&mut sub.refs);
        let node = parsed?;
        if let Some(t) = extra {
            return Err(rule_err(format!("In rule '{}', the lookup '{}' has unexpected text '{}'.", p.rule, text.trim(), tok_text(&t)), vec![], None));
        }
        if !matches!(node, Node::Ref(_) | Node::Parent { .. }) {
            return Err(rule_err(format!("In rule '{}', the lookup '{}' must be attr(...), parent(...) or a reference.", p.rule, text.trim()), vec![],
                                Some("Write Currency:attr(Entity, \"Currency\"), Region:parent(Region) or Currency:Settings![Entity Currency].")));
        }
        out.push(LOOKUP);
        out.push_str(&nodes.len().to_string());
        nodes.push(node);
        i = end;
    }
    Ok((out, nodes))
}

/// rules.py _subset_item.
fn subset_item(dim: Option<String>, name: &str) -> Item {
    if name.starts_with('{') && name.ends_with('}') && name.len() >= 2 {
        (dim, name[1..name.len() - 1].trim().to_string(), true)
    } else {
        (dim, name.to_string(), false)
    }
}

/// rules.py _readings: qualified at each colon whose left side is a dimension of the cube, then
/// the whole text as a name.
fn readings(model: &Model, c: usize, text: &str) -> Vec<Item> {
    let dims: Vec<String> = model.cubes[c].dims.iter().map(|&d| normalise(&model.dims[d].name)).collect();
    let mut out: Vec<Item> = text.char_indices().filter(|&(i, ch)| ch == ':' && dims.contains(&normalise(&text[..i])))
        .map(|(i, _)| subset_item(Some(text[..i].trim().to_string()), text[i + 1..].trim())).collect();
    out.push(subset_item(None, text));
    out
}

/// rules.py _names: does the item name an element, or a subset, of the cube?
fn names_something(model: &Model, c: usize, item: &Item) -> bool {
    let (dim_name, name, is_subset) = item;
    let dims = model.cubes[c].dims.iter().copied().filter(|&d| dim_name.as_ref().map_or(true, |n| normalise(n) == normalise(&model.dims[d].name)));
    let dims: Vec<usize> = dims.collect();
    if *is_subset {
        return dims.iter().any(|&d| model.subsets[d].iter().any(|s| normalise(&py_str(&s["name"])) == normalise(name)));
    }
    dims.iter().any(|&d| model.dims[d].has(name))
}

/// rules.py _group_items: format 1 reads a reference against the cube's names, so a name is
/// written exactly as it is. From each comma, the longest run of comma-separated text that
/// names something is one item; text that names nothing is split at its first colon.
/// An element list in a target, {a, b, c}, as an item's name: LIST and the text inside the braces.
const LIST: char = '\u{1}';

/// rules.py _lists_out: braces holding a comma are an element list, replaced by a placeholder.
fn lists_out(model: &Model, c: usize, content: &str) -> (String, Vec<String>) {
    let subsets: Vec<String> = model.cubes[c].dims.iter().flat_map(|&d| model.subsets[d].iter().map(|s| normalise(&py_str(&s["name"])))).collect();
    let chars: Vec<char> = content.chars().collect();
    let (mut out, mut lists, mut i) = (String::new(), Vec::new(), 0);
    while i < chars.len() {
        if chars[i] == '{' {
            if let Some(end) = chars[i..].iter().position(|&c| c == '}').map(|p| p + i) {
                let inner: String = chars[i + 1..end].iter().collect();
                if end > i && inner.contains(',') && !subsets.contains(&normalise(&inner)) {
                    out.push_str(&format!("{{{LIST}{}}}", lists.len()));
                    lists.push(inner);
                    i = end + 1;
                    continue;
                }
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    (out, lists)
}

fn group_items(model: &Model, c: usize, content: &str) -> Vec<Item> {
    let (content, lists) = lists_out(model, c, content);
    group_plain(model, c, &content).into_iter().map(|(d, n, sub)| match n.strip_prefix(LIST) {
        Some(k) => (d, format!("{LIST}{}", lists[k.parse::<usize>().unwrap()]), sub),
        None => (d, n, sub),
    }).collect()
}

fn group_plain(model: &Model, c: usize, content: &str) -> Vec<Item> {
    if content.trim().is_empty() {
        return Vec::new(); // Cube![] (4b.5)
    }
    let parts: Vec<&str> = content.split(',').collect();
    let mut items = Vec::new();
    let mut k = 0;
    while k < parts.len() {
        let mut found = None;
        for j in (k + 1..=parts.len()).rev() {
            let text = parts[k..j].join(",");
            if let Some(hit) = readings(model, c, text.trim()).into_iter().find(|r| names_something(model, c, r)) {
                found = Some((hit, j));
                break;
            }
        }
        match found {
            Some((hit, j)) => {
                items.push(hit);
                k = j;
            }
            None => {
                let text = parts[k].trim();
                items.push(match text.split_once(':') {
                    Some((d, n)) => subset_item(Some(d.trim().to_string()), n.trim()),
                    None => subset_item(None, text),
                });
                k += 1;
            }
        }
    }
    items
}

/// rules.py _close: the ']' closing the '[' at `start`; format 1 lets a name hold balanced brackets.
fn close_bracket(chars: &[char], start: usize, fmt: u64) -> Option<usize> {
    if fmt == 0 {
        return chars[start..].iter().position(|&c| c == ']').map(|p| p + start);
    }
    let mut depth = 0;
    for (i, &c) in chars.iter().enumerate().skip(start) {
        if c == '[' {
            depth += 1;
        } else if c == ']' {
            depth -= 1;
            if depth == 0 {
                return Some(i);
            }
        }
    }
    None
}

/// Python's str(Decimal(text)) for the rule language's numbers (digits, optionally .digits).
fn decimal_text(n: &str) -> String {
    let (int_part, frac) = n.split_once('.').map_or((n, None), |(a, b)| (a, Some(b)));
    let int_part = int_part.trim_start_matches('0');
    let int_part = if int_part.is_empty() { "0" } else { int_part };
    match frac {
        Some(f) => format!("{int_part}.{f}"),
        None => int_part.to_string(),
    }
}

fn parse_header(text: &str, keyword: &str) -> Option<(String, String, String)> {
    // ^\s*rule\s+([A-Za-z_]\w*)\s+<keyword>\s+(\w+)\s*:\s*(.*)$  (dot matches newlines; keyword at or for)
    let t = text.trim_start();
    let rest = t.strip_prefix("rule")?;
    if !rest.starts_with(char::is_whitespace) {
        return None;
    }
    let rest = rest.trim_start();
    let first = rest.chars().next()?;
    if !(first.is_ascii_alphabetic() || first == '_') {
        return None;
    }
    let name_end = rest.find(|c: char| !is_word(c)).unwrap_or(rest.len());
    let name = &rest[..name_end];
    let rest = &rest[name_end..];
    if !rest.starts_with(char::is_whitespace) {
        return None;
    }
    let rest = rest.trim_start().strip_prefix(keyword)?;
    if !rest.starts_with(char::is_whitespace) {
        return None;
    }
    let rest = rest.trim_start();
    let level_end = rest.find(|c: char| !is_word(c)).unwrap_or(rest.len());
    if level_end == 0 {
        return None;
    }
    let level = &rest[..level_end];
    let rest = rest[level_end..].trim_start().strip_prefix(':')?;
    Some((name.to_string(), level.to_string(), rest.trim_start().to_string()))
}

/// rules.py _resolve_subset: a subset in a rule's target, its position and its members, which
/// must not change with data, so the rule's region is fixed when the model compiles.
fn resolve_subset(model: &Model, c: usize, dim_name: Option<&String>, sname: &str, rule: &str) -> Res<(usize, Vec<u32>)> {
    let cube = &model.cubes[c];
    let names = |p: usize| -> Vec<String> { model.subsets[cube.dims[p]].iter().map(|s| py_str(&s["name"])).collect() };
    let pos = match dim_name {
        Some(d) => model.dim_index(c, d).map_err(|e| as_rule_err(rule, e))?,
        None => {
            let hits: Vec<usize> = (0..cube.dims.len()).filter(|&p| names(p).iter().any(|n| normalise(n) == normalise(sname))).collect();
            if hits.is_empty() {
                let mut opts = Vec::new();
                for p in 0..cube.dims.len() {
                    let own: Vec<String> = names(p).into_iter().filter(|n| !is_system_name(n)).collect();
                    for m in closest(sname, &own, 3) {
                        opts.push(format!("{}:{{{m}}}", model.dim(c, p).name));
                    }
                }
                return Err(rule_err(format!("In rule '{rule}', '{{{sname}}}' is not a subset of any dimension of cube '{}'.", cube.name), opts,
                                    Some("Fix the subset name, or qualify it as Dimension:{Subset}.")));
            }
            if hits.len() > 1 {
                return Err(rule_err(format!("In rule '{rule}', subset '{{{sname}}}' is ambiguous in cube '{}'.", cube.name),
                                    hits.iter().map(|&p| format!("{}:{{{sname}}}", model.dim(c, p).name)).collect(), Some("Qualify it with its dimension.")));
            }
            hits[0]
        }
    };
    let dim = model.dim(c, pos);
    let all = names(pos);
    let Some(i) = all.iter().position(|n| normalise(n) == normalise(sname)) else {
        let near = closest(sname, &all, 5);
        return Err(rule_err(format!("In rule '{rule}': Dimension '{}' has no subset '{sname}'.", dim.name), if near.is_empty() { all } else { near },
                            Some("Use one of its subsets (listed); describe_model lists every dimension's subsets.")));
    };
    let def: crate::subsets::SubsetDef = serde_json::from_value(model.subsets[cube.dims[pos]][i].clone()).expect("a resolved subset");
    if model.subsets[cube.dims[pos]][i].get("scope").is_some() {
        return Err(rule_err(format!("In rule '{rule}', subset '{}' of '{}' is private, so it cannot be a rule's target.", def.name, dim.name), vec![],
                            Some("Make the subset shared, or target a shared one: a rule changes numbers everyone sees.")));
    }
    if let Some(reason) = crate::subsets::changes_with(&def) {
        return Err(rule_err(format!("In rule '{rule}', subset '{}' of '{}' changes with {reason}, so it cannot be a rule's target.", def.name, dim.name), vec![],
                            Some("Target a subset defined by its hierarchy, name patterns or a picklist, whose members do not change with the data.")));
    }
    model.rule_subsets.lock().unwrap_or_else(|p| p.into_inner()).insert((cube.dims[pos], i));
    let ids = crate::subsets::fixed_members(dim, &def, |e| dim.elements[e as usize].name.clone());
    if ids.is_empty() {
        return Err(rule_err(format!("In rule '{rule}', subset '{}' of '{}' has no elements.", def.name, dim.name), vec![],
                            Some("Target a subset with at least one element.")));
    }
    Ok((pos, ids))
}

/// rules.py _resolve_list: an element list's dimension and elements, each the longest run of
/// comma-separated text naming one.
fn resolve_list(model: &Model, c: usize, dim_name: Option<&String>, text: &str, rule: &str) -> Res<(usize, Vec<u32>)> {
    let Some(dn) = dim_name else {
        return Err(rule_err(format!("In rule '{rule}', the list {{{text}}} needs its dimension, as Product:{{{text}}}."), vec![],
                            Some("Name the dimension before the braces.")));
    };
    let pos = model.dim_index(c, dn).map_err(|e| as_rule_err(rule, e))?;
    let dim = model.dim(c, pos);
    let parts: Vec<&str> = text.split(',').collect();
    let mut ids = Vec::new();
    let mut k = 0;
    'outer: while k < parts.len() {
        for j in (k + 1..=parts.len()).rev() {
            let name = parts[k..j].join(",");
            if let Some(e) = dim.lookup(name.trim()) {
                ids.push(e); // names and aliases, as Dimension.has
                k = j;
                continue 'outer;
            }
        }
        dim.resolve(parts[k].trim()).map_err(|e| as_rule_err(rule, e))?;
        unreachable!("resolve refused a name has() did not find");
    }
    Ok((pos, ids))
}

fn resolve_items(model: &Model, c: usize, items: &[Item], rule: &str, _fmt: u64,
                 mut members: Option<&mut HashMap<usize, Vec<u32>>>) -> Res<Vec<(usize, u32)>> {
    let cube = &model.cubes[c];
    let nd = cube.dims.len();
    let mut out: Vec<(usize, u32)> = Vec::new();
    for (dim_name, name, is_subset) in items {
        if let Some(index) = name.strip_prefix(LOOKUP) {
            let Some(d) = dim_name.as_ref().filter(|_| members.is_none()) else {
                return Err(rule_err(format!("In rule '{rule}', a lookup must follow a dimension's name in a reference it reads, as Currency:attr(Entity, \"Currency\")."),
                                    vec![], Some("A rule's target names its elements; lookups go in the references on the right.")));
            };
            let pos = model.dim_index(c, d).map_err(|e| as_rule_err(rule, e))?;
            if out.iter().any(|o| o.0 == pos) {
                return Err(rule_err(format!("In rule '{rule}', a reference names dimension '{}' twice.", model.dim(c, pos).name), vec![],
                                    Some("Give each dimension at most once per reference.")));
            }
            out.push((pos, LOOKUP_MARK - index.parse::<u32>().unwrap()));
            continue;
        }
        let sname = is_subset.then(|| name.clone());
        if let (Some(text), true) = (name.strip_prefix(LIST).filter(|_| *is_subset), members.is_none()) {
            return Err(rule_err(format!("In rule '{rule}', a reference names a list of elements {{{text}}}, but only a rule's target can."), vec![],
                                Some("Name one element in the reference; the target can cover many.")));
        }
        if sname.is_some() && members.is_none() {
            return Err(rule_err(format!("In rule '{rule}', a reference names subset '{{{name}}}', but only a rule's target can name a subset."), vec![],
                                Some("Name one element in the reference; the target can cover many.")));
        }
        let mut found: Option<Vec<u32>> = None;
        let (pos, element) = if let Some(text) = sname.as_ref().and_then(|n| n.strip_prefix(LIST)) {
            let (pos, ids) = resolve_list(model, c, dim_name.as_ref(), text, rule)?;
            found = Some(ids);
            (pos, SUBSET)
        } else if let Some(sname) = &sname {
            let (pos, ids) = resolve_subset(model, c, dim_name.as_ref(), sname, rule)?;
            found = Some(ids);
            (pos, SUBSET)
        } else { match dim_name {
            Some(d) => {
                let pos = model.dim_index(c, d).map_err(|e| as_rule_err(rule, e))?;
                (pos, model.dim(c, pos).resolve(name).map_err(|e| as_rule_err(rule, e))?)
            }
            None => {
                let hits: Vec<usize> = (0..nd).filter(|&p| model.dim(c, p).has(name)).collect();
                if hits.is_empty() {
                    let mut opts = Vec::new();
                    for p in 0..nd {
                        let d = model.dim(c, p);
                        for m in closest(name, &d.names(), 3) {
                            opts.push(format!("{}:{m}", d.name));
                        }
                    }
                    return Err(rule_err(format!("In rule '{rule}', '{name}' is not an element of any dimension of cube '{}'.", cube.name), opts,
                                        Some("Fix the element name, or qualify it as Dimension:Element.")));
                }
                if hits.len() > 1 {
                    return Err(rule_err(format!("In rule '{rule}', '{name}' is ambiguous in cube '{}'.", cube.name),
                                        hits.iter().map(|&p| format!("{}:{name}", model.dim(c, p).name)).collect(), Some("Qualify it with its dimension.")));
                }
                (hits[0], model.dim(c, hits[0]).resolve(name).map_err(|e| as_rule_err(rule, e))?)
            }
        } };
        if out.iter().any(|o| o.0 == pos) {
            return Err(rule_err(format!("In rule '{rule}', a reference names dimension '{}' twice.", model.dim(c, pos).name), vec![],
                                Some("Give each dimension at most once per reference.")));
        }
        if let (Some(ids), Some(m)) = (found, members.as_deref_mut()) {
            m.insert(pos, ids);
        }
        out.push((pos, element));
    }
    Ok(out)
}

/// attr(Dim, "Attribute") reads #_Dim![#_Dim_:Attribute] at the cell's element (rules.py _attr_ref).
fn attr_ref(model: &Model, c: usize, r: &mut RefDef, rule: &str) -> Res<()> {
    let (dim_text, attribute) = r.attr_of.clone().unwrap();
    let pos = dimension_pos(model, c, rule, &dim_text)?;
    let dim = model.dim(c, pos);
    if dim.live_attributes().is_empty() {
        return Err(rule_err(format!("In rule '{rule}', attr reads an attribute of '{}', which declares none.", dim.name), vec![],
                            Some(&format!("Declare it under the dimension's \"attributes\", such as \"attributes\": {{\"{attribute}\": {{\"kind\": \"text\"}}}}."))));
    }
    let names: Vec<String> = dim.live_attributes();
    let Some(found) = names.iter().find(|n| normalise(n) == normalise(&attribute)) else {
        return Err(rule_err(format!("In rule '{rule}', '{}' has no attribute '{attribute}'.", dim.name), closest_or_all(&attribute, &names),
                            Some("Use one of the dimension's attributes.")));
    };
    let adim = crate::meta::attribute_dimension_name(&dim.name);
    r.cube_name = Some(crate::meta::attribute_cube_name(&dim.name));
    r.items = vec![(Some(adim.clone()), found.clone(), false)];
    r.content = format!("{adim}:{found}");
    Ok(())
}

/// Move lookup marks from overrides to `lookups`, a parent() checked against the rule's cube
/// (rules.py _resolve_lookups). Text reads are marked by compile_rule.
fn resolve_lookups(model: &Model, c: usize, r: &mut RefDef, rule: &str) -> Res<()> {
    let marks: Vec<(usize, u32)> = r.overrides.iter().filter(|o| o.1 != SUBSET && o.1 > LOOKUP_MARK - 1_000_000).cloned().collect();
    r.overrides.retain(|o| !(o.1 != SUBSET && o.1 > LOOKUP_MARK - 1_000_000));
    for (pos, mark) in marks {
        let mut node = r.lookup_nodes[(LOOKUP_MARK - mark) as usize].clone();
        let d = model.cubes[r.cube].dims[pos];
        if let Node::Parent { name, pos: ppos, func, .. } = &mut node {
            let mine = dimension_pos(model, c, rule, name)?;
            let md = model.cubes[c].dims[mine];
            if md != d {
                return Err(rule_err(format!("In rule '{rule}', {func}({}) gives an element of '{}', but the reference reads it as '{}'.",
                                            model.dims[md].name, model.dims[md].name, model.dims[d].name), vec![],
                                    Some(&format!("Write {0}:{func}({0}).", model.dims[d].name))));
            }
            *name = model.dims[d].name.clone();
            *ppos = mine;
        }
        r.lookups.push((pos, node));
    }
    r.lookups.sort_by_key(|l| l.0);
    Ok(())
}

fn resolve_ref(model: &Model, c: usize, r: &mut RefDef, rule: &str, target: bool) -> Res<()> {
    let fmt = model.format;
    if r.attr_of.is_some() {
        attr_ref(model, c, r, rule)?;
    }
    let Some(cube_name) = r.cube_name.clone() else {
        r.cube = c;
        if fmt > 0 {
            r.items = group_items(model, c, &r.content);
        }
        let mut members = HashMap::new();
        r.overrides = resolve_items(model, c, &r.items, rule, fmt, target.then_some(&mut members))?;
        r.members = members;
        resolve_lookups(model, c, r, rule)?;
        return Ok(());
    };
    let other = model.cube_index(&cube_name).map_err(|e| as_rule_err(rule, e))?;
    if model.cubes[other].deleted && !model.cubes[c].deleted {
        // 8b: a deleted cube is read by no live rule
        let live: Vec<String> = model.cubes.iter().filter(|x| x.kind != "input" && !x.deleted).map(|x| x.name.clone()).collect();
        return Err(as_rule_err(rule, model_err(format!("There is no cube '{cube_name}'."), live, Some("Use one of the model's cubes."))));
    }
    r.cube = other;
    if fmt > 0 {
        r.items = group_items(model, other, &r.content);
    }
    r.overrides = resolve_items(model, other, &r.items, rule, fmt, None)?;
    resolve_lookups(model, c, r, rule)?;
    r.shared = Vec::new();
    for pos in 0..model.cubes[other].dims.len() {
        if r.overrides.iter().any(|o| o.0 == pos) || r.lookups.iter().any(|l| l.0 == pos) {
            continue;
        }
        let d = model.cubes[other].dims[pos];
        if let Some(mine) = model.cubes[c].dims.iter().position(|&x| x == d) {
            r.shared.push((pos, mine));
        } else if model.dims[d].n() == 1 {
            r.overrides.push((pos, 0));
        } else {
            let dim = &model.dims[d];
            return Err(rule_err(
                format!("In rule '{rule}', cube '{}' has dimension '{}', which cube '{}' does not, so the reference must pin it.",
                        model.cubes[other].name, dim.name, model.cubes[c].name),
                dim.elements.iter().take(10).map(|e| format!("{}:{}", dim.name, e.name)).collect(),
                Some(&format!("Add an item such as {}![..., {}:{}].", model.cubes[other].name, dim.name, dim.elements[0].name))));
        }
    }
    Ok(())
}

/// A rule header's name, level word and body, after `keyword` (at or for), for niisa upgrade.
pub fn rule_header(text: &str, keyword: &str) -> Option<(String, String, String)> {
    parse_header(text, keyword)
}

pub const DOC_KEYS_PUB: [&str; 8] = DOC_KEYS;

/// rules.py _parse_rule_1: a format 1 header, `rule <name> for leaves|totals|all:`.
fn parse_header_1(text: &str) -> Res<(String, String, String)> {
    let Some((name, word, body)) = parse_header(text, "for") else {
        if let Some((name, level, _)) = parse_header(text, "at") {
            let word = LEVEL_WORDS.iter().find(|w| w.1 == level).map_or("leaves", |w| w.0);
            return Err(rule_err(format!("Rule '{name}' is written in format 0 ('at {level}')."),
                                LEVEL_WORDS.iter().map(|w| format!("rule {name} for {}:", w.0)).collect(),
                                Some(&format!("Format 1 names the level in words: rule {name} for {word}: ..."))));
        }
        let shown: String = text.trim().chars().take(80).collect();
        let t = text.trim();
        let prefix = if t.chars().nth(1) == Some(':') { match t.chars().next().map(|c| c.to_ascii_lowercase()) { Some('n') => Some("leaves"), Some('c') => Some("totals"), _ => None } } else { None };
        if let Some(level) = prefix {
            let rest: String = t[2..].trim().chars().take(60).collect();
            return Err(rule_err(format!("Could not read rule: '{shown}'. A {}: prefix is written as the level 'for {level}', with a name.", t[..1].to_uppercase()),
                                vec![format!("rule <name> for {level}: {rest}")],
                                Some("Start with 'rule', give a name, then 'for leaves' (N:), 'for totals' (C:) or 'for all' (no prefix), and a colon.")));
        }
        return Err(rule_err(format!("Could not read rule: '{shown}'."),
                            LEVEL_WORDS.iter().map(|w| format!("rule <name> for {}: [Target] = <expression>", w.0)).collect(),
                            Some("Start with 'rule', give a name, 'for' and a level, and a colon.")));
    };
    let Some(&(_, level)) = LEVEL_WORDS.iter().find(|w| w.0 == word.to_lowercase()) else {
        return Err(rule_err(format!("Rule '{name}' has unknown level '{word}'."), LEVEL_WORDS.iter().map(|w| w.0.to_string()).collect(),
                            Some("Use leaves for rules on leaf cells, whose results consolidate; all for ratios at every level; \
and totals for rules on totals only (their leaves keep their inputs).")));
    };
    Ok((name, level.to_string(), body))
}

/// rules.py parse_rule's format 0 header: `rule <name> at leaf_only|all_levels|totals_only:`.
fn compile_header_0(text: &str) -> Res<(String, String, String)> {
    let Some((name, level, body)) = parse_header(text, "at") else {
        let shown: String = text.trim().chars().take(80).collect();
        return Err(rule_err(format!("Could not read rule: '{shown}'."),
                            vec!["rule <name> at leaf_only: [Target] = <expression>".into(), "rule <name> at all_levels: [Target] = <expression>".into(),
                                 "rule <name> at totals_only: [Target] = <expression>".into()],
                            Some("Start with 'rule', give a name, an evaluation level and a colon.")));
    };
    if level != "leaf_only" && level != "all_levels" && level != "totals_only" {
        return Err(rule_err(format!("Rule '{name}' has unknown evaluation level '{level}'."), vec!["leaf_only".into(), "all_levels".into(), "totals_only".into()],
                            Some("Use leaf_only for base-level rules whose results consolidate, all_levels for ratios at every level, and totals_only for rules on totals only (their leaves keep their inputs).")));
    }
    Ok((name, level, body))
}

// ----- stet and input (4b.2c; rules.py) --------------------------------------------------------

/// model.py input_cube_name: the companion holding the inputs under a cube's rules that stet.
pub fn input_cube_name(cube: &str) -> String {
    format!("{SYSTEM_PREFIX}input_{cube}")
}

/// How many allocate calls the expression holds, at any depth (rules.py _allocate_calls).
fn allocate_calls(node: &Node) -> usize {
    let here = matches!(node, Node::Call(f, _) if f == "allocate") as usize;
    here + match node {
        Node::Neg(x) => allocate_calls(x),
        Node::Bin(_, l, r) => allocate_calls(l) + allocate_calls(r),
        Node::Call(_, a) => a.iter().map(allocate_calls).sum(),
        _ => 0,
    }
}

/// allocate (docs/allocations.md; rules.py _check_allocate): the whole expression of a rule for
/// leaves, its pool and driver total each one cell's reference.
fn check_allocate(name: &str, level: &str, expr: &Node) -> Res<()> {
    let n = allocate_calls(expr);
    if n == 0 {
        return Ok(());
    }
    let shape = format!("rule {name} for leaves: <target> = allocate(<pool>, <driver>, <driver total>)");
    let Node::Call(f, args) = expr else {
        return Err(rule_err(format!("Rule '{name}' uses allocate inside a larger expression; allocate is the whole expression, so a pool's parts can be rounded together."),
                            vec![], Some(&format!("Write it as: {shape}. Scale the pool or the driver inside the arguments."))));
    };
    if n > 1 || f != "allocate" {
        return Err(rule_err(format!("Rule '{name}' uses allocate inside a larger expression; allocate is the whole expression, so a pool's parts can be rounded together."),
                            vec![], Some(&format!("Write it as: {shape}. Scale the pool or the driver inside the arguments."))));
    }
    if level != "leaf_only" {
        return Err(rule_err(format!("Rule '{name}' allocates, so it goes in a rule for leaves: the parts are stored and rounded together."),
                            vec![], Some(&format!("Write it as: {shape}."))));
    }
    if !args.iter().all(|a| matches!(a, Node::Ref(_))) {
        return Err(rule_err(format!("In rule '{name}', allocate's pool, driver and driver total are each a reference to one cell, such as Rebates![Total Rebates]: the parts that read the same two cells are rounded together."),
                            vec![], Some(&format!("Write it as: {shape}."))));
    }
    Ok(())
}

fn has_leaves(node: &Node) -> bool {
    match node {
        Node::Leaves { .. } => true,
        Node::Neg(x) => has_leaves(x),
        Node::Bin(_, l, r) => has_leaves(l) || has_leaves(r),
        Node::Call(_, a) => a.iter().any(has_leaves),
        _ => false,
    }
}

fn has_stet(n: &Node) -> bool {
    match n {
        Node::Stet => true,
        Node::Bin(_, l, r) => has_stet(l) || has_stet(r),
        Node::Neg(x) => has_stet(x),
        Node::Call(_, a) => a.iter().any(has_stet),
        _ => false,
    }
}

/// rules.py text_stets: does the rule's text use stet? A rule that does not parse says no here.
fn text_stets(text: &str, fmt: u64) -> bool {
    let parsed = (|| -> Res<Node> {
        let (name, _, body) = if fmt > 0 { parse_header_1(text)? } else { compile_header_0(text)? };
        let mut p = Parser { toks: tokenize(&body, &name, fmt)?, pos: 0, rule: &name, refs: Vec::new(), fmt };
        let Tok::Ref(None, _) = p.take()? else { return Err(rule_err("", vec![], None)) };
        p.expect('=')?;
        let expr = p.expr()?;
        if p.peek().is_some() {
            return Err(rule_err("", vec![], None));
        }
        Ok(expr)
    })();
    parsed.is_ok_and(|e| has_stet(&e))
}

/// rules.py _check_stet: stet only as a branch of if (b, c) or ifempty (b), nested any depth.
fn check_stet(rule: &str, n: &Node, tail: bool) -> Res<()> {
    match n {
        Node::Stet if !tail => Err(rule_err(format!("Rule '{rule}' uses stet inside a calculation; stet can only be a branch of if or ifempty."), vec![],
                                            Some("Write it as a whole branch, as in if(Version = \"Actual\", stet, [Units] * [Price])."))),
        Node::Call(f, a) if f == "if" || f == "ifempty" => {
            for (i, x) in a.iter().enumerate() {
                check_stet(rule, x, tail && i > 0)?;
            }
            Ok(())
        }
        Node::Bin(_, l, r) => check_stet(rule, l, false).and_then(|_| check_stet(rule, r, false)),
        Node::Neg(x) => check_stet(rule, x, false),
        Node::Call(_, a) => a.iter().try_for_each(|x| check_stet(rule, x, false)),
        _ => Ok(()),
    }
}

/// rules.py _held_ref: input([X]) reads the companion of the cube it names.
fn held_ref(model: &Model, c: usize, r: &mut RefDef, rule: &str) -> Res<()> {
    let read = &model.cubes[r.cube].name;
    let name = input_cube_name(read);
    let Some(hc) = model.cubes.iter().position(|x| x.name == name) else {
        return Err(rule_err(format!("Rule '{rule}' reads input(...) of cube '{read}', which has no rule with stet, so it holds no inputs under rule cells."), vec![],
                            Some("input([X]) reads the input held under a rule cell that stets; read [X] itself for an ordinary input.")));
    };
    if r.cube_name.is_none() {
        let n = model.cubes[c].dims.len();
        r.shared = (0..n).filter(|p| !r.overrides.iter().any(|o| o.0 == *p)).map(|p| (p, p)).collect();
    }
    r.cube_name = Some(name);
    r.cube = hc;
    Ok(())
}

fn compile_rule(model: &Model, c: usize, text: &str, fmt: u64) -> Res<Rule> {
    compile_rule_as(model, c, text, fmt, None)
}

/// compile_rule, or with `rights` (rules.py compile_rights) a rights rule: its results, the right
/// names, turned into numbers once parsed.
fn compile_rule_as(model: &Model, c: usize, text: &str, fmt: u64, rights: Option<&str>) -> Res<Rule> {
    let (name, level, body) = if fmt > 0 || rights.is_some() { parse_header_1(text)? } else { compile_header_0(text)? };
    let mut p = Parser { toks: tokenize(&body, &name, fmt)?, pos: 0, rule: &name, refs: Vec::new(), fmt };
    let first = p.take()?;
    let Tok::Ref(None, content) = first else {
        return Err(rule_err(format!("Rule '{name}' must start with a target reference in this cube, such as [Reporting Amt]."), vec![], None));
    };
    {
        let mut probe = Parser { toks: vec![], pos: 0, rule: &name, refs: Vec::new(), fmt };
        if !split_lookups(&mut probe, &content)?.1.is_empty() {
            return Err(rule_err(format!("In rule '{name}', the target has a lookup; a lookup must follow a dimension's name in a reference it reads."), vec![],
                                Some("A rule's target names its elements; lookups go in the references on the right.")));
        }
    }
    let mut target = RefDef { cube_name: None, items: parse_items(&content, &name)?, content: content.clone(), cube: c, ..Default::default() };
    p.expect('=')?;
    let expr = p.expr()?;
    if let Some(t) = p.peek() {
        return Err(rule_err(format!("Rule '{name}' has unexpected text after the expression: '{}'.", tok_text(t)), vec![], None));
    }
    let expr = match rights {
        Some(what) => rights_results(expr, what)?,
        None => expr,
    };
    let mut refs = std::mem::take(&mut p.refs);
    resolve_ref(model, c, &mut target, &name, true)?;
    for r in refs.iter_mut() {
        resolve_ref(model, c, r, &name, false)?;
        if r.held != 0 {
            held_ref(model, c, r, &name)?;
        }
    }
    let inner: Vec<usize> = refs.iter().flat_map(|r| r.lookups.iter().filter_map(|l| match l.1 { Node::Ref(i) => Some(i), _ => None })).collect();
    for i in inner {
        refs[i].reads_text = true;
    }
    let (expr, kind) = typed(model, c, &name, expr, &mut refs)?;
    need_number(model, c, &name, &kind)?;
    check_allocate(&name, &level, &expr)?;
    if level != "totals_only" && has_leaves(&expr) {
        return Err(rule_err(format!("Rule '{name}' reads the leaves under a total (avgleaves, countleaves or lastleaf), so it goes in a rule for totals."), vec![],
                            Some(&format!("Write it as: rule {name} for totals: <target> = <expression>."))));
    }
    let mut stet_ref = None;
    if has_stet(&expr) {
        if matches!(expr, Node::Stet) {
            return Err(rule_err(format!("Rule '{name}' is stet everywhere, so it calculates nothing."), vec![],
                                Some("Delete the rule, or stet only in a branch: if(<condition>, stet, <calculation>).")));
        }
        check_stet(&name, &expr, true)?;
        let hc = model.cube_index(&input_cube_name(&model.cubes[c].name))?;
        let n = model.cubes[c].dims.len();
        refs.push(RefDef { cube_name: Some(model.cubes[hc].name.clone()), cube: hc, shared: (0..n).map(|p| (p, p)).collect(), ..Default::default() });
        stet_ref = Some(refs.len() - 1);
    }
    let target_sets: Vec<(usize, std::sync::Arc<Vec<bool>>)> = target
        .overrides
        .iter()
        .map(|&(pos, e)| {
            let d = model.dim(c, pos);
            // for leaves: a total stands for its leaves; for totals and for all: exactly the
            // element named (rules.py compile_rule).
            let cells = |e: u32| if level == "leaf_only" { d.leaf_set_under(e) } else {
                let mut only = vec![false; d.n()];
                only[e as usize] = true;
                std::sync::Arc::new(only)
            };
            if e != SUBSET {
                return (pos, cells(e));
            }
            let mut union = vec![false; d.n()];
            for &m in &target.members[&pos] {
                for (x, &inside) in cells(m).iter().enumerate() {
                    union[x] |= inside;
                }
            }
            (pos, std::sync::Arc::new(union))
        })
        .collect();
    // A rights rule stores nothing: it is worked out per combination it varies over (rights_rules.py).
    if rights.is_none() {
        check_no_text(model, c, &name, &target_sets, &refs)?;
    }
    let rule = Rule { name, level, text: text.split_whitespace().collect::<Vec<_>>().join(" "), refs, expr, target: target_sets, description: None, stet_ref };
    if rights.is_none() {
        check_fan(model, c, &rule)?;
    }
    Ok(rule)
}

// ----- elements as values (4b.2b; rules.py _typed) ---------------------------------------------

enum Kind {
    Number,
    Element(usize),
    Text(String),
    /// A reference that reads text cells (4b.3a; rules.py ("textref", ref)).
    TextRef(usize),
}

fn need_number(model: &Model, c: usize, rule: &str, kind: &Kind) -> Res<()> {
    match kind {
        Kind::Number => Ok(()),
        Kind::Element(p) => {
            let d = model.dim(c, *p);
            Err(rule_err(format!("Rule '{rule}' uses {}, an element, where a number is expected.", d.name), vec![],
                         Some(&format!("Compare an element with = or <>, as in {} = \"{}\", or test it with isleaf, level or isancestor.", d.name, d.elements[0].name))))
        }
        Kind::Text(t) => Err(rule_err(format!("Rule '{rule}' uses the name \"{t}\" where a number is expected."), vec![],
                                      Some("A quoted name is an element: compare it with a dimension, as in Cost Centre = \"CC1\"."))),
        Kind::TextRef(_) => Ok(()), // check_no_text refuses it, naming the text cells
    }
}

fn dimension_pos(model: &Model, c: usize, rule: &str, name: &str) -> Res<usize> {
    let cube = &model.cubes[c];
    if let Some(p) = (0..cube.dims.len()).find(|&p| normalise(&model.dim(c, p).name) == normalise(name)) {
        return Ok(p);
    }
    let names: Vec<String> = (0..cube.dims.len()).map(|p| model.dim(c, p).name.clone()).collect();
    Err(rule_err(format!("Rule '{rule}' names '{name}', which is not a dimension of cube '{}'.", cube.name), closest_or_all(name, &names),
                 Some("Element names go inside square brackets, for example [Revenue]; a dimension's name stands for the cell's element in it.")))
}

fn element_in(model: &Model, c: usize, rule: &str, pos: usize, text: &str) -> Res<Node> {
    let d = model.dim(c, pos);
    match d.resolve(text) {
        Ok(e) => Ok(Node::Element { name: d.name.clone(), pos, eid: Some(e) }),
        Err(err) => Err(rule_err(format!("In rule '{rule}': {}", err.problem), err.options, err.suggestion.as_deref())),
    }
}

/// A quoted name with no dimension beside it: "Dim:Element", or the one dimension that has it.
fn element_anywhere(model: &Model, c: usize, rule: &str, text: &str) -> Res<Node> {
    let n = model.cubes[c].dims.len();
    if let Some((head, rest)) = text.split_once(':') {
        if let Some(p) = (0..n).find(|&p| normalise(&model.dim(c, p).name) == normalise(head)) {
            return element_in(model, c, rule, p, rest.trim());
        }
    }
    let found: Vec<usize> = (0..n).filter(|&p| model.dim(c, p).lookup(text).is_some()).collect();
    match found.len() {
        1 => element_in(model, c, rule, found[0], text),
        0 => {
            let all: Vec<String> = (0..n).flat_map(|p| model.dim(c, p).names()).collect();
            Err(rule_err(format!("In rule '{rule}', \"{text}\" is not an element of any dimension of cube '{}'.", model.cubes[c].name),
                         closest(text, &all, 5), Some("Check the spelling, or use search_elements to find the right name.")))
        }
        _ => Err(rule_err(format!("In rule '{rule}', \"{text}\" is an element of more than one dimension."),
                          found.iter().map(|&p| format!("{}:{text}", model.dim(c, p).name)).collect(), Some("Name the dimension, as in \"Dim:Element\"."))),
    }
}

/// Does the reference read a date attribute (rules.py _reads_date_attribute)?
fn reads_date_attribute(model: &Model, r: &RefDef) -> bool {
    let cube = &model.cubes[r.cube];
    cube.kind == "attribute" && r.overrides.iter().find(|o| o.0 == 1).is_some_and(|&(_, a)| {
        a != SUBSET && a < LOOKUP_MARK - 1_000_000 && cube.of.is_some_and(|d| model.dims[d].attributes.get(a as usize).is_some_and(|x| x.1 == "date"))
    })
}

/// Does the reference read text cells wherever it reads (rules.py _reads_text_cells)?
fn reads_text_cells(model: &Model, r: &RefDef) -> bool {
    let other = r.cube;
    let sets: Vec<(usize, std::sync::Arc<Vec<bool>>)> = r.overrides.iter().filter(|o| o.1 != SUBSET).map(|&(p, e)| {
        let mut v = vec![false; model.dim(other, p).n()];
        v[e as usize] = true;
        (p, std::sync::Arc::new(v))
    }).collect();
    if text_element(model, other, &sets).is_none() {
        return false;
    }
    // every cell it can reach is text (rules.py _all_text)
    for &p in &model.cubes[other].type_dims {
        let dim = model.dim(other, p);
        let allowed: Vec<u32> = match sets.iter().find(|s| s.0 == p) {
            Some((_, cells)) => (0..dim.n() as u32).filter(|&e| cells[e as usize]).collect(),
            None => (0..dim.n() as u32).collect(),
        };
        let types: Vec<Option<NT>> = allowed.iter().map(|&e| dim.elements[e as usize].ntype).collect();
        if types.iter().all(|t| t.is_some()) {
            return types.iter().all(|t| t.is_some_and(|t| t.text));
        }
    }
    false
}

/// = or <> with a text read (rules.py _text_comparison).
fn text_comparison(model: &Model, c: usize, rule: &str, f: String, typed_args: Vec<(Node, Kind)>, refs: &mut [RefDef]) -> Res<(Node, Kind)> {
    let mut it = typed_args.into_iter();
    let (mut left, mut lk) = it.next().unwrap();
    let (mut right, mut rk) = it.next().unwrap();
    if !matches!(lk, Kind::TextRef(_)) {
        std::mem::swap(&mut left, &mut right);
        std::mem::swap(&mut lk, &mut rk);
    }
    let Kind::TextRef(i) = lk else { unreachable!() };
    match rk {
        Kind::TextRef(_) => Err(rule_err(format!("Rule '{rule}' compares two text reads."), vec![],
                                         Some("Compare a text read with an element or a quoted text: attr(Account, \"Type\") = \"Revenue\"."))),
        Kind::Number => Err(rule_err(format!("Rule '{rule}' compares a text read with a number."), vec![],
                                     Some("Compare it with an element or a quoted text: attr(Account, \"Type\") = \"Revenue\"."))),
        Kind::Element(p) => {
            refs[i].reads_text = true;
            let _ = (model, c);
            Ok((Node::Call(f, vec![Node::Lookup(Box::new(left), p), right]), Kind::Number))
        }
        Kind::Text(t) => {
            refs[i].reads_text = true;
            Ok((Node::TextIs { r: i, text: t, negate: f == "<>" }, Kind::Number))
        }
    }
}

fn typed(model: &Model, c: usize, rule: &str, node: Node, refs: &mut [RefDef]) -> Res<(Node, Kind)> {
    Ok(match node {
        Node::Ref(i) => {
            if reads_date_attribute(model, &refs[i]) {
                refs[i].reads_text = true;
                return Ok((Node::Date { r: i, explicit: false }, Kind::Number)); // a date attribute reads as its day number (4b.3)
            }
            let k = if reads_text_cells(model, &refs[i]) { Kind::TextRef(i) } else { Kind::Number };
            (node, k)
        }
        Node::DateCall(arg) => {
            let (arg, kind) = typed(model, c, rule, *arg, refs)?;
            if let Node::Date { r, .. } = arg {
                return Ok((Node::Date { r, explicit: true }, Kind::Number));
            }
            let Kind::TextRef(i) = kind else {
                return Err(rule_err(format!("Rule '{rule}' gives date something that is not text; it takes a quoted date or a text read."), vec![],
                                    Some("Write date(\"2025-11-13\") or date(attr(Employee, \"Start\")).")));
            };
            refs[i].reads_text = true;
            (Node::Date { r: i, explicit: true }, Kind::Number)
        }
        Node::Parent { name, func, offset, .. } => {
            let pos = dimension_pos(model, c, rule, &name)?;
            (Node::Parent { name: model.dim(c, pos).name.clone(), pos, func, offset }, Kind::Element(pos))
        }
        Node::Lookup(..) | Node::TextIs { .. } | Node::Date { .. } | Node::Leaves { .. } => unreachable!("typed() makes these"),
        Node::Num(_) | Node::Stet => (node, Kind::Number),
        Node::Text(t) => (Node::Text(t.clone()), Kind::Text(t)),
        Node::Element { name, .. } => {
            let pos = dimension_pos(model, c, rule, &name)?;
            (Node::Element { name: model.dim(c, pos).name.clone(), pos, eid: None }, Kind::Element(pos))
        }
        Node::Neg(x) => {
            let (x, k) = typed(model, c, rule, *x, refs)?;
            need_number(model, c, rule, &k)?;
            (Node::Neg(Box::new(x)), Kind::Number)
        }
        Node::Bin(op, l, r) => {
            let (l, lk) = typed(model, c, rule, *l, refs)?;
            need_number(model, c, rule, &lk)?;
            let (r, rk) = typed(model, c, rule, *r, refs)?;
            need_number(model, c, rule, &rk)?;
            (Node::Bin(op, Box::new(l), Box::new(r)), Kind::Number)
        }
        Node::Call(f, args) if matches!(f.as_str(), "avgleaves" | "countleaves" | "lastleaf") => {
            // reads the leaves under the cell (rules for totals; compile_rule checks)
            let spec = crate::functions::by_name(&f).expect("parsed functions are in the registry");
            let mut it = args.into_iter();
            let first = it.next().unwrap();
            let r = match first {
                Node::Ref(i) if refs[i].cube_name.is_none() && refs[i].held == 0 && refs[i].lookups.is_empty() && !reads_text_cells(model, &refs[i]) => i,
                _ => {
                    return Err(rule_err(format!("Rule '{rule}' gives {f} something other than a number cell of this cube; it reads the leaves under a total of one."), vec![],
                                        Some(&format!("Give it a reference to this cube, as in {}.", spec.example))));
                }
            };
            let mut pos = None;
            if f == "lastleaf" {
                let (second, kind) = typed(model, c, rule, it.next().unwrap(), refs)?;
                match (second, kind) {
                    (Node::Element { pos: p, eid: None, .. }, Kind::Element(_)) => pos = Some(p),
                    _ => {
                        return Err(rule_err(format!("Rule '{rule}' gives lastleaf something other than a dimension's name as its second argument."), vec![],
                                            Some(&format!("Name the dimension whose last leaf it reads: {}.", spec.example))));
                    }
                }
            }
            refs[r].leaves = true;
            let f: &'static str = match f.as_str() { "avgleaves" => "avg", "countleaves" => "count", _ => "last" };
            (Node::Leaves { f, r, pos }, Kind::Number)
        }
        Node::Call(f, args) => {
            let spec = crate::functions::by_name(&f).expect("parsed functions are in the registry");
            let mut typed_args = Vec::new();
            for a in args {
                typed_args.push(typed(model, c, rule, a, refs)?);
            }
            if spec.takes_elements {
                let mut it = typed_args.into_iter();
                let (first, kind) = it.next().unwrap();
                let first = match kind {
                    Kind::TextRef(_) => {
                        return Err(rule_err(format!("Rule '{rule}' gives {f} a text read; it takes an element."), vec![],
                                            Some(&format!("Give it a dimension's name or a quoted element: {}. A text read can be its second argument, as in isancestor(\"Total\", attr(Employee, \"Cost Centre\")).", spec.example))));
                    }
                    Kind::Text(t) => element_anywhere(model, c, rule, &t)?,
                    Kind::Element(_) => first,
                    Kind::Number => {
                        return Err(rule_err(format!("Rule '{rule}' gives {f} a number; it takes an element."), vec![],
                                            Some(&format!("Give it a dimension's name (the cell's element) or a quoted element: {}.", spec.example))));
                    }
                };
                let pos = match &first {
                    Node::Element { pos, .. } | Node::Parent { pos, .. } => *pos,
                    _ => unreachable!(),
                };
                let mut out = vec![first];
                if f == "isancestor" {
                    let d = model.dim(c, pos);
                    let (second, kind) = it.next().unwrap_or((Node::Element { name: d.name.clone(), pos, eid: None }, Kind::Element(pos)));
                    out.push(match kind {
                        Kind::Text(t) => element_in(model, c, rule, pos, &t)?,
                        Kind::TextRef(i) => {
                            refs[i].reads_text = true;
                            Node::Lookup(Box::new(second), pos)
                        }
                        Kind::Element(p) if p == pos => second,
                        _ => {
                            return Err(rule_err(format!("Rule '{rule}' asks isancestor about an element that is not in {}.", d.name), vec![],
                                                Some(&format!("Both arguments are elements of one dimension: isancestor(\"{}\", {}).", d.elements[0].name, d.name))));
                        }
                    });
                }
                return Ok((Node::Call(f, out), Kind::Number));
            }
            if spec.compares_elements && typed_args.iter().any(|(_, k)| matches!(k, Kind::TextRef(_))) {
                return text_comparison(model, c, rule, f, typed_args, refs);
            }
            if spec.compares_elements && typed_args.iter().any(|(_, k)| !matches!(k, Kind::Number)) {
                let mut it = typed_args.into_iter();
                let (mut left, mut lk) = it.next().unwrap();
                let (mut right, mut rk) = it.next().unwrap();
                if let (Kind::Text(_), Kind::Text(_)) = (&lk, &rk) {
                    return Err(rule_err(format!("Rule '{rule}' compares two quoted names."), vec![], Some("Compare a dimension with a name, as in Cost Centre = \"CC1\".")));
                }
                let swapped = matches!(lk, Kind::Text(_));
                if swapped {
                    std::mem::swap(&mut left, &mut right);
                    std::mem::swap(&mut lk, &mut rk);
                }
                let Kind::Element(lp) = lk else {
                    return Err(rule_err(format!("Rule '{rule}' compares a number with an element."), vec![], Some("Compare an element with an element: Cost Centre = \"CC1\".")));
                };
                let right = match rk {
                    Kind::Text(t) => element_in(model, c, rule, lp, &t)?,
                    Kind::Element(rp) if rp == lp => right,
                    other => {
                        let what = match other {
                            Kind::Element(rp) => format!("an element of {}", model.dim(c, rp).name),
                            _ => "a number".to_string(),
                        };
                        return Err(rule_err(format!("Rule '{rule}' compares an element of {} with {what}.", model.dim(c, lp).name), vec![],
                                            Some("Compare two elements of one dimension.")));
                    }
                };
                let args = if swapped { vec![right, left] } else { vec![left, right] };
                return Ok((Node::Call(f, args), Kind::Number));
            }
            let mut out = Vec::new();
            for (a, k) in typed_args {
                need_number(model, c, rule, &k)?;
                out.push(a);
            }
            (Node::Call(f, out), Kind::Number)
        }
    })
}

/// A text element whose cells the box can reach, as "Dimension:Element" (rules.py _text_element).
/// A cell's type comes from the first type dimension whose element has a type, so a text
/// element counts only if the earlier type dimensions can leave the type open.
fn text_element(model: &Model, c: usize, sets: &[(usize, std::sync::Arc<Vec<bool>>)]) -> Option<String> {
    for &p in &model.cubes[c].type_dims {
        let dim = model.dim(c, p);
        let allowed: Vec<u32> = match sets.iter().find(|s| s.0 == p) {
            Some((_, cells)) => (0..dim.n() as u32).filter(|&e| cells[e as usize]).collect(),
            None => (0..dim.n() as u32).collect(),
        };
        if let Some(&e) = allowed.iter().find(|&&e| dim.elements[e as usize].ntype.is_some_and(|t| t.text)) {
            return Some(format!("{}:{}", dim.name, dim.elements[e as usize].name));
        }
        if allowed.iter().all(|&e| dim.elements[e as usize].ntype.is_some()) {
            return None;
        }
    }
    None
}

/// Text cells hold input only: a rule may neither calculate nor read them (rules.py _check_no_text).
fn check_no_text(model: &Model, c: usize, name: &str, target: &[(usize, std::sync::Arc<Vec<bool>>)], refs: &[RefDef]) -> Res<()> {
    if let Some(hit) = text_element(model, c, target) {
        return Err(rule_err(format!("Rule '{name}' targets text cells ({hit}); rules cannot calculate text yet."), vec![],
                            Some("Narrow the target to numeric elements, for example by naming the measure it calculates.")));
    }
    for r in refs {
        if r.reads_text {
            continue; // read as text: a lookup, or a text comparison (4b.3a)
        }
        let other = r.cube;
        let one = |p: usize, e: u32| {
            let mut v = vec![false; model.dim(other, p).n()];
            v[e as usize] = true;
            std::sync::Arc::new(v)
        };
        let mut sets: Vec<(usize, std::sync::Arc<Vec<bool>>)> = Vec::new();
        if r.cube_name.is_none() {
            sets.extend(target.iter().filter(|(p, _)| !r.overrides.iter().any(|o| o.0 == *p)).cloned());
        } else {
            for &(ref_pos, my_pos) in &r.shared {
                if let Some((_, cells)) = target.iter().find(|s| s.0 == my_pos) {
                    sets.push((ref_pos, cells.clone()));
                }
            }
        }
        sets.extend(r.overrides.iter().map(|&(p, e)| (p, one(p, e))));
        if let Some(hit) = text_element(model, other, &sets) {
            return Err(rule_err(format!("Rule '{name}' reads text cells ({hit}) in cube '{}'; rules cannot read text yet.", model.cubes[other].name),
                                vec![], Some("Name a numeric element in the reference, or narrow the rule's target so the reference cannot reach text.")));
        }
    }
    Ok(())
}

// ----- rule dependencies (rule order: the first matching rule wins) -----------------------------

type Cells = std::sync::Arc<Vec<bool>>;
type RBox = Vec<(usize, Cells)>;

fn get(b: &RBox, pos: usize) -> Option<&Cells> {
    b.iter().find(|x| x.0 == pos).map(|x| &x.1)
}

fn set_in(b: &mut RBox, pos: usize, cells: Cells) {
    match b.iter_mut().find(|x| x.0 == pos) {
        Some(x) => x.1 = cells,
        None => b.push((pos, cells)),
    }
}

fn disjoint(a: &[bool], b: &[bool]) -> bool {
    !a.iter().zip(b).any(|(x, y)| *x && *y)
}

fn subtract(bx: &RBox, other: &RBox, universe: &[Cells]) -> Vec<RBox> {
    if (0..universe.len()).any(|p| matches!((get(bx, p), get(other, p)), (Some(a), Some(b)) if disjoint(a, b))) {
        return vec![bx.clone()];
    }
    let mut pieces = Vec::new();
    let mut rest = bx.clone();
    for (pos, allowed) in other {
        let current = get(&rest, *pos).cloned().unwrap_or_else(|| universe[*pos].clone());
        let outside: Vec<bool> = current.iter().zip(allowed.iter()).map(|(c, a)| *c && !*a).collect();
        if outside.iter().any(|&x| x) {
            let mut piece = rest.clone();
            set_in(&mut piece, *pos, std::sync::Arc::new(outside));
            pieces.push(piece);
        }
        let inside: Vec<bool> = current.iter().zip(allowed.iter()).map(|(c, a)| *c && *a).collect();
        set_in(&mut rest, *pos, std::sync::Arc::new(inside));
    }
    pieces
}

fn effective_regions(model: &Model, c: usize, rules: &[Rule]) -> Vec<Vec<RBox>> {
    let nd = model.cubes[c].dims.len();
    let every: Vec<Cells> = (0..nd).map(|p| std::sync::Arc::new(vec![true; model.dim(c, p).n()])).collect();
    let leaves: Vec<Cells> = (0..nd).map(|p| { let d = model.dim(c, p); std::sync::Arc::new((0..d.n() as u32).map(|e| d.is_leaf(e)).collect()) }).collect();
    let mut out = Vec::new();
    for (i, rule) in rules.iter().enumerate() {
        let universe = if rule.leaf_only() { &leaves } else { &every };
        let mut boxes: Vec<RBox> = vec![rule.target.clone()];
        for earlier in &rules[..i] {
            if earlier.level != "all_levels" && earlier.level != rule.level {
                continue;
            }
            boxes = boxes.iter().flat_map(|b| subtract(b, &earlier.target, universe)).collect();
            if boxes.is_empty() {
                break;
            }
        }
        out.push(boxes);
    }
    out
}

fn ref_region(model: &Model, c: usize, bx: &RBox, r: &RefDef, leaf_only: bool) -> RBox {
    let mut region = Vec::new();
    for pos in 0..model.cubes[c].dims.len() {
        let d = model.dim(c, pos);
        if r.lookups.iter().any(|l| l.0 == pos) {
            continue; // a lookup may read any element (4b.3a)
        }
        if let Some(&(_, e)) = r.overrides.iter().find(|o| o.0 == pos) {
            region.push((pos, d.descendants(e)));
        } else if let Some(cells) = get(bx, pos) {
            let mut u = vec![false; d.n()];
            for (x, &inn) in cells.iter().enumerate() {
                if inn {
                    for (y, &v) in d.descendants(x as u32).iter().enumerate() {
                        u[y] |= v;
                    }
                }
            }
            region.push((pos, std::sync::Arc::new(u)));
        } else if leaf_only {
            region.push((pos, std::sync::Arc::new((0..d.n() as u32).map(|e| d.is_leaf(e)).collect())));
        }
    }
    region
}

/// rules.py _read_region: cells of the cube a reference reads (its own or another) from the
/// cells of bx, per position in that cube; a position left out may be any element.
fn read_region(model: &Model, c: usize, bx: &RBox, r: &RefDef, leaf_only: bool) -> RBox {
    if r.cube_name.is_none() {
        return ref_region(model, c, bx, r, leaf_only);
    }
    let rc = r.cube;
    let mut region = Vec::new();
    for pos in 0..model.cubes[rc].dims.len() {
        let d = model.dim(rc, pos);
        if r.lookups.iter().any(|l| l.0 == pos) {
            continue; // any element
        }
        if let Some(&(_, e)) = r.overrides.iter().find(|o| o.0 == pos) {
            if (e as usize) < d.n() {
                region.push((pos, d.descendants(e)));
            }
        } else if let Some(&(_, mine)) = r.shared.iter().find(|s| s.0 == pos) {
            if let Some(cells) = get(bx, mine) {
                let mut u = vec![false; d.n()];
                for (x, &inn) in cells.iter().enumerate() {
                    if inn {
                        for (y, &v) in d.descendants(x as u32).iter().enumerate() {
                            u[y] |= v;
                        }
                    }
                }
                region.push((pos, std::sync::Arc::new(u)));
            } else if leaf_only {
                region.push((pos, std::sync::Arc::new((0..d.n() as u32).map(|e| d.is_leaf(e)).collect())));
            }
        }
    }
    region
}

type Shift = Option<(String, i8)>;

/// rules.py ModelGraph: a model's rules as a graph. regions: the cells each rule calculates, per
/// (cube, rule); edges: the rules each reads in this model, with the shift of a prev()/next() read
/// by dimension name; reads: its reads of link cubes (rule, link cube, cells read there, shift).
pub struct ModelGraph {
    nodes: Vec<(usize, usize)>,
    regions: HashMap<usize, Vec<Vec<RBox>>>,
    edges: Vec<Vec<(usize, Shift)>>,
    reads: Vec<(usize, usize, RBox, Shift)>,
}

impl ModelGraph {
    fn new(model: &Model) -> ModelGraph {
        let cubes: Vec<usize> = (0..model.cubes.len()).filter(|&c| !model.cubes[c].rules.is_empty() && !model.cubes[c].deleted).collect();
        let mut regions: HashMap<usize, Vec<Vec<RBox>>> = HashMap::new();
        let mut nodes: Vec<(usize, usize)> = Vec::new();
        for &c in &cubes {
            regions.insert(c, effective_regions(model, c, &model.cubes[c].rules));
            nodes.extend((0..model.cubes[c].rules.len()).map(|r| (c, r)));
        }
        let mut edges: Vec<Vec<(usize, Shift)>> = vec![Vec::new(); nodes.len()];
        let mut reads = Vec::new();
        for (me, &(c, ri)) in nodes.iter().enumerate() {
            let rule = &model.cubes[c].rules[ri];
            for r in &rule.refs {
                let rc = if r.cube_name.is_none() { c } else { r.cube };
                if r.held != 0 {
                    continue; // the inputs held under rule cells
                }
                let link = model.cubes[rc].kind == "link" && !model.cubes[rc].deleted;
                if !link && !regions.contains_key(&rc) {
                    continue; // a cube without rules
                }
                let shift = ref_shift(r).map(|(p, s)| (model.dim(rc, p).name.clone(), s));
                for bx in &regions[&c][ri] {
                    let region = read_region(model, c, bx, r, rule.leaf_only());
                    if link {
                        reads.push((me, rc, region, shift.clone()));
                        continue;
                    }
                    let nd = model.cubes[rc].dims.len();
                    let all_leaves = region.len() == nd
                        && region.iter().all(|(pos, cells)| { let d = model.dim(rc, *pos); cells.iter().enumerate().all(|(x, &b)| !b || d.is_leaf(x as u32)) });
                    for (oi, other) in model.cubes[rc].rules.iter().enumerate() {
                        if other.level == "totals_only" && (all_leaves || r.leaves) {
                            continue;
                        }
                        let to = nodes.iter().position(|&x| x == (rc, oi)).unwrap();
                        let edge = (to, shift.clone());
                        if !edges[me].contains(&edge) && regions[&rc][oi].iter().any(|b| overlaps(&region, b)) {
                            edges[me].push(edge);
                        }
                    }
                }
            }
        }
        ModelGraph { nodes, regions, edges, reads }
    }

    /// The rules of cube c whose cells overlap region, as node indexes.
    fn rules_reading(&self, c: usize, region: &RBox) -> Vec<usize> {
        let Some(rs) = self.regions.get(&c) else { return Vec::new() };
        (0..rs.len()).filter(|&ri| rs[ri].iter().any(|b| overlaps(region, b)))
            .map(|ri| self.nodes.iter().position(|&x| x == (c, ri)).unwrap()).collect()
    }
}

/// rules.py _refuse_cycles: no cycle of unshifted reads; in each group reading each other, every
/// shifted read the same way along the same dimension.
fn refuse_cycles(edges: &[Vec<(usize, Shift)>], label: &dyn Fn(usize) -> String, cycle_problem: &dyn Fn(&[usize]) -> String,
                 shifts_problem: &dyn Fn(&[usize]) -> String, explain: &dyn Fn(usize, usize) -> Option<(String, Option<Total>)>, links: bool) -> Res<()> {
    fn visit(i: usize, edges: &[Vec<(usize, Shift)>], state: &mut [u8], path: &mut Vec<usize>) -> Option<Vec<usize>> {
        state[i] = 1;
        path.push(i);
        for (d, shift) in &edges[i] {
            if shift.is_some() {
                continue;
            }
            if state[*d] == 1 {
                let from = path.iter().position(|x| x == d).unwrap();
                let mut cycle = path[from..].to_vec();
                cycle.push(*d);
                return Some(cycle);
            }
            if state[*d] == 0 {
                if let Some(cycle) = visit(*d, edges, state, path) {
                    return Some(cycle);
                }
            }
        }
        path.pop();
        state[i] = 2;
        None
    }
    let mut state = vec![0u8; edges.len()];
    for n in 0..edges.len() {
        if state[n] == 0 {
            if let Some(cycle) = visit(n, edges, &mut state, &mut Vec::new()) {
                let mut whys = Vec::new();
                let mut totals = Vec::new();
                for w in cycle.windows(2) {
                    if let Some((text, total)) = explain(w[0], w[1]) {
                        whys.push(text);
                        totals.extend(total);
                    }
                }
                return Err(rule_err(format!("{} {}", cycle_problem(&cycle), whys.join(" ")), vec![], Some(&fix_text(&totals, links))));
            }
        }
    }
    let _ = label;
    let all: Vec<Vec<usize>> = edges.iter().map(|es| es.iter().map(|e| e.0).collect()).collect();
    for group in strong_groups(&all) {
        let mut shifts: Vec<&(String, i8)> = Vec::new();
        for &n in &group {
            for (d, s) in &edges[n] {
                if let Some(s) = s.as_ref().filter(|_| group.contains(d)) {
                    if !shifts.contains(&s) {
                        shifts.push(s);
                    }
                }
            }
        }
        if shifts.len() > 1 {
            let mut members = group.clone();
            members.sort();
            return Err(rule_err(shifts_problem(&members), vec![],
                                Some("Rules that read each other must do so along one dimension, one way: all with prev() or all with next() on it.")));
        }
    }
    Ok(())
}

fn sorted_names(mut names: Vec<String>) -> String {
    names.sort_by_key(|s| s.to_lowercase());
    names.dedup();
    names.join(", ")
}

/// rules.py check_model_cycles: rules of different cubes may not read each other round in a
/// circle. Cycles within one cube were refused by check_cycles.
fn check_model_cycles(model: &Model) -> Res<()> {
    let g = ModelGraph::new(model);
    let label = |n: usize| format!("{}: {}", model.cubes[g.nodes[n].0].name, model.cubes[g.nodes[n].0].rules[g.nodes[n].1].name);
    refuse_cycles(&g.edges, &label,
                  &|c| format!("Rules in cubes {} form a cycle: {}.", sorted_names(c.iter().map(|&x| model.cubes[g.nodes[x].0].name.clone()).collect()),
                               c.iter().map(|&x| label(x)).collect::<Vec<_>>().join(" -> ")),
                  &|ms| format!("Rules in different cubes read each other along more than one dimension or direction: {}.", ms.iter().map(|&x| label(x)).collect::<Vec<_>>().join(", ")),
                  &|x, y| {
                      let ((ca, ra), (cb, rb)) = (g.nodes[x], g.nodes[y]);
                      edge_why(model, ca, &model.cubes[ca].rules[ra], &g.regions[&ca][ra], model, cb, &model.cubes[cb].rules[rb], &g.regions[&cb][rb], None)
                          .map(|(r, region, bx)| why_text(model, cb, r, &region, &bx, &label(x), &label(y), "", None))
                  }, false)
}

/// A model document compiled with its rule graph, for check_models_cycles (the server's check).
pub struct Parsed {
    pub name: String,
    model: Model,
    graph: ModelGraph,
}

pub fn parse_graph(doc: &Value) -> Res<Parsed> {
    let model = parse_model(doc)?;
    let graph = ModelGraph::new(&model);
    Ok(Parsed { name: model.name.clone(), model, graph })
}

/// rules.py link_source_region: the cells of the source cube a link cube's cells (region) are
/// filled from; any element where that cannot be told, so a loop is never missed.
fn link_source_region(link: &Value, reader: &Model, lc: usize, region: &RBox, source: &Model, sc: usize) -> RBox {
    let pins: HashMap<String, String> = link["pins"].as_object().map(|p| p.iter().map(|(k, v)| (normalise(k), py_str(v))).collect()).unwrap_or_default();
    let by_source: HashMap<String, String> = link["map"].as_object().map(|m| m.iter()
        .filter(|(_, s)| s["attribute"].is_null()).filter_map(|(k, s)| s["dimension"].as_str().map(|d| (normalise(d), k.clone()))).collect()).unwrap_or_default();
    let lpos = |name: &str| (0..reader.cubes[lc].dims.len()).find(|&p| normalise(&reader.dim(lc, p).name) == normalise(name));
    let mut out = Vec::new();
    for pos in 0..source.cubes[sc].dims.len() {
        let d = source.dim(sc, pos);
        let key = normalise(&d.name);
        if let Some(pin) = pins.get(&key) {
            if let Some(&e) = d.by_name.get(&normalise(pin)) {
                out.push((pos, d.descendants(e)));
            }
        } else if let Some(lp) = by_source.get(&key).and_then(|k| lpos(k)) {
            let Some(cells) = get(region, lp) else { continue };
            let ld = reader.dim(lc, lp);
            if [ld, d].iter().any(|x| x.attributes.iter().any(|a| a.1 == "alias")) {
                continue; // elements may match by alias, whose values are data a commit can change unchecked: any element
            }
            let ids: Vec<Option<u32>> = cells.iter().enumerate().filter(|(_, &b)| b)
                .map(|(x, _)| d.by_name.get(&normalise(&ld.elements[x].name)).copied()).collect();
            if ids.iter().all(|i| i.is_some()) {
                let mut u = vec![false; d.n()];
                for i in ids.into_iter().flatten() {
                    for (y, &v) in d.descendants(i).iter().enumerate() {
                        u[y] |= v;
                    }
                }
                out.push((pos, std::sync::Arc::new(u)));
            }
        }
    }
    out
}

/// rules.py check_models_cycles: rules of different models may not read each other round in a
/// circle through links. Cycles within one model were refused when it compiled.
pub fn check_models_cycles(models: &[&Parsed]) -> Res<()> {
    let mut start = Vec::new();
    let mut edges: Vec<Vec<(usize, Shift)>> = Vec::new();
    for p in models {
        let at = edges.len();
        start.push(at);
        edges.extend(p.graph.edges.iter().map(|es| es.iter().map(|(d, s)| (at + d, s.clone())).collect::<Vec<_>>()));
    }
    for (mi, p) in models.iter().enumerate() {
        for (me, lc, region, shift) in &p.graph.reads {
            let lname = &p.model.cubes[*lc].name;
            let Some(link) = p.model.links.iter().find(|l| l["name"].as_str().is_some_and(|n| normalise(n) == normalise(lname))) else { continue };
            let Some(si) = models.iter().position(|q| link["model"].as_str().is_some_and(|m| normalise(m) == normalise(&q.name))) else { continue };
            let src = models[si];
            let Some(sc) = link["cube"].as_str().and_then(|c| (0..src.model.cubes.len()).find(|&x| normalise(&src.model.cubes[x].name) == normalise(c))) else { continue };
            let sregion = link_source_region(link, &p.model, *lc, region, &src.model, sc);
            let sshift: Shift = shift.as_ref().and_then(|(dn, s)| {
                let m = link["map"].as_object()?.iter().find(|(k, _)| normalise(k) == normalise(dn))?.1;
                if !m["attribute"].is_null() {
                    return None;
                }
                let sd = m["dimension"].as_str()?;
                let name = src.model.cubes[sc].dims.iter().map(|&d| src.model.dims[d].name.clone()).find(|n| normalise(n) == normalise(sd)).unwrap_or_else(|| sd.to_string());
                Some((name, *s))
            });
            for other in src.graph.rules_reading(sc, &sregion) {
                let edge = (start[si] + other, sshift.clone());
                if !edges[start[mi] + me].contains(&edge) {
                    edges[start[mi] + me].push(edge);
                }
            }
        }
    }
    let at = |n: usize| { let mi = (0..start.len()).rev().find(|&i| start[i] <= n).unwrap(); (mi, n - start[mi]) };
    let label = |n: usize| { let (mi, k) = at(n); let p = models[mi]; let (c, r) = p.graph.nodes[k];
                             format!("{}::{}: {}", p.name, p.model.cubes[c].name, p.model.cubes[c].rules[r].name) };
    refuse_cycles(&edges, &label,
                  &|c| format!("Rules in models {} read each other through links in a cycle: {}.", sorted_names(c.iter().map(|&x| models[at(x).0].name.clone()).collect()),
                               c.iter().map(|&x| label(x)).collect::<Vec<_>>().join(" -> ")),
                  &|ms| format!("Rules in different models read each other through links along more than one dimension or direction: {}.", ms.iter().map(|&x| label(x)).collect::<Vec<_>>().join(", ")),
                  &|x, y| {
                      let ((ma, ka), (mb, kb)) = (at(x), at(y));
                      let (pa, pb) = (models[ma], models[mb]);
                      let ((ca, ra), (cb, rb)) = (pa.graph.nodes[ka], pb.graph.nodes[kb]);
                      let (rule_a, rule_b) = (&pa.model.cubes[ca].rules[ra], &pb.model.cubes[cb].rules[rb]);
                      if ma == mb {
                          return edge_why(&pa.model, ca, rule_a, &pa.graph.regions[&ca][ra], &pb.model, cb, rule_b, &pb.graph.regions[&cb][rb], None)
                              .map(|(r, region, bx)| why_text(&pb.model, cb, r, &region, &bx, &label(x), &label(y), "", None));
                      }
                      for l in &pa.model.links {
                          let (Some(lm), Some(lcube), Some(lname)) = (l["model"].as_str(), l["cube"].as_str(), l["name"].as_str()) else { continue };
                          if normalise(lm) != normalise(&pb.name) || normalise(lcube) != normalise(&pb.model.cubes[cb].name) {
                              continue;
                          }
                          let Some(lc) = (0..pa.model.cubes.len()).find(|&k| normalise(&pa.model.cubes[k].name) == normalise(lname)) else { continue };
                          if let Some((r, region, bx)) = edge_why(&pa.model, ca, rule_a, &pa.graph.regions[&ca][ra], &pb.model, cb, rule_b, &pb.graph.regions[&cb][rb], Some((l, lc))) {
                              let mut pins = HashMap::new();
                              if let Some(ps) = l["pins"].as_object() {
                                  for pos in 0..pb.model.cubes[cb].dims.len() {
                                      let d = pb.model.dim(cb, pos);
                                      if let Some((_, v)) = ps.iter().find(|(k, _)| normalise(k) == normalise(&d.name)) {
                                          if let Some(&e) = d.by_name.get(&normalise(&py_str(v))) {
                                              pins.insert(pos, e);
                                          }
                                      }
                                  }
                              }
                              let through = format!(" through link '{lname}' from {}::{}", pb.name, pb.model.cubes[cb].name);
                              return Some(why_text(&pb.model, cb, r, &region, &bx, &label(x), &label(y), &through, Some(&pins)));
                          }
                      }
                      None
                  }, true)
}

fn overlaps(region: &RBox, target: &RBox) -> bool {
    region.iter().all(|(pos, allowed)| get(target, *pos).map_or(true, |t| !disjoint(allowed, t)))
}

/// A same-cube reference that reads along one dimension only by prev() or next() (4b.4;
/// rules.py ref_shift): (its position, -1 back or +1 forward).
fn ref_shift(r: &RefDef) -> Option<(usize, i8)> {
    match &r.lookups[..] {
        [(pos, Node::Parent { func, .. })] if *func != "parent" => Some((*pos, if *func == "prev" { -1 } else { 1 })),
        _ => None,
    }
}

fn rule_dependencies(model: &Model, c: usize, rules: &[Rule]) -> Vec<Vec<usize>> {
    rule_dependency_edges(model, c, rules).into_iter().map(|es| {
        let mut out: Vec<usize> = Vec::new();
        for (d, _) in es {
            if !out.contains(&d) {
                out.push(d);
            }
        }
        out
    }).collect()
}

/// rule_dependencies with each edge's shift, an edge per reference that makes it (rules.py rule_dependency_edges).
fn rule_dependency_edges(model: &Model, c: usize, rules: &[Rule]) -> Vec<Vec<(usize, Option<(usize, i8)>)>> {
    let regions = effective_regions(model, c, rules);
    let mut deps: Vec<Vec<(usize, Option<(usize, i8)>)>> = vec![Vec::new(); rules.len()];
    for (ri, rule) in rules.iter().enumerate() {
        for r in &rule.refs {
            if r.cube_name.is_some() {
                continue;
            }
            for bx in &regions[ri] {
                let region = ref_region(model, c, bx, r, rule.leaf_only());
                // A read of leaf cells only cannot reach a totals_only rule's cells.
                let nd = model.cubes[c].dims.len();
                let all_leaves = region.len() == nd
                    && region.iter().all(|(pos, cells)| { let d = model.dim(c, *pos); cells.iter().enumerate().all(|(x, &b)| !b || d.is_leaf(x as u32)) });
                for (oi, other) in rules.iter().enumerate() {
                    if other.level == "totals_only" && (all_leaves || r.leaves) { // avgleaves & co. read stored leaves only
                        continue;
                    }
                    let edge = (oi, ref_shift(r));
                    if !deps[ri].contains(&edge) && regions[oi].iter().any(|b| overlaps(&region, b)) {
                        deps[ri].push(edge);
                    }
                }
            }
        }
    }
    deps
}

/// Rules may read each other only along one dimension, one way (4b.4; rules.py _check_cycles).
fn check_cycles(model: &Model, c: usize, rules: &[Rule]) -> Res<()> {
    let edges = rule_dependency_edges(model, c, rules);
    let unshifted: Vec<Vec<usize>> = edges.iter().map(|es| es.iter().filter(|e| e.1.is_none()).map(|e| e.0).collect()).collect();
    check_unshifted_cycles(model, c, rules, &unshifted)?;
    let all: Vec<Vec<usize>> = edges.iter().map(|es| es.iter().map(|e| e.0).collect()).collect();
    for group in strong_groups(&all) {
        let mut shifts: Vec<(usize, i8)> = Vec::new();
        for &n in &group {
            for &(d, s) in &edges[n] {
                if let Some(s) = s.filter(|_| group.contains(&d)) {
                    if !shifts.contains(&s) {
                        shifts.push(s);
                    }
                }
            }
        }
        if shifts.len() > 1 {
            let mut names = group.clone();
            names.sort();
            let names: Vec<&str> = names.iter().map(|&i| rules[i].name.as_str()).collect();
            return Err(rule_err(format!("Rules in cube '{}' read each other along more than one dimension or direction: {}.", model.cubes[c].name, names.join(", ")),
                                vec![], Some("Rules that read each other must do so along one dimension, one way: all with prev() or all with next() on it.")));
        }
        if let Some(&(pos, _)) = shifts.first() {
            refuse_totals_along(model, c, rules, &group, pos)?;
        }
    }
    Ok(())
}

/// rules.py _reads_total_at: what a same-cube reference reads as a total of the dimension at
/// `pos` (parent() on it, or a consolidated element named there), as written.
fn reads_total_at(model: &Model, c: usize, r: &RefDef, pos: usize) -> Option<String> {
    for (p, node) in &r.lookups {
        if let (true, Node::Parent { name, func: "parent", .. }) = (*p == pos, node) {
            return Some(format!("parent({name})"));
        }
    }
    let d = model.dim(c, pos);
    r.overrides.iter().find(|o| o.0 == pos && o.1 != SUBSET && !d.is_leaf(o.1)).map(|o| d.elements[o.1 as usize].name.clone())
}

/// rules.py _refuse_totals_along: rules reading each other along a dimension by prev() (or
/// next()) end at the first period, unless one of them reads a total of that dimension from the
/// others: a total holds later periods too (Q1 holds March), so a cell reads itself and
/// recalculates without end (Nov 29: a rule in Claude Desktop hung the server).
fn refuse_totals_along(model: &Model, c: usize, rules: &[Rule], group: &[usize], pos: usize) -> Res<()> {
    let regions = effective_regions(model, c, rules);
    let mut members = group.to_vec();
    members.sort();
    for &ri in &members {
        let rule = &rules[ri];
        for r in &rule.refs {
            if r.cube_name.is_some() || ref_shift(r).is_some() {
                continue;
            }
            let Some(read) = reads_total_at(model, c, r, pos) else { continue };
            for bx in &regions[ri] {
                let region = ref_region(model, c, bx, r, rule.leaf_only());
                if members.iter().any(|&o| regions[o].iter().any(|b| overlaps(&region, b))) {
                    let dim = &model.dim(c, pos).name;
                    let names: Vec<&str> = members.iter().map(|&i| rules[i].name.as_str()).collect();
                    return Err(rule_err(
                        format!("Rules in cube '{}' read each other along {dim} ({}), and rule '{}' reads a total of {dim} from them ({dim}:{read}): \
                                 a total holds later {dim} elements too, so its cells would read themselves.", model.cubes[c].name, names.join(", "), rule.name),
                        vec![], Some(&format!("Read the {dim} total from a cube or measure these rules do not calculate, or add up the earlier elements with prev()."))));
                }
            }
        }
    }
    Ok(())
}

/// Groups of rules that read each other (rules.py _strong_groups: Tarjan, in the same order).
fn strong_groups(deps: &[Vec<usize>]) -> Vec<Vec<usize>> {
    struct T<'a> { deps: &'a [Vec<usize>], index: Vec<Option<usize>>, low: Vec<usize>, stack: Vec<usize>, on: Vec<bool>, next: usize, out: Vec<Vec<usize>> }
    fn visit(t: &mut T, v: usize) {
        t.index[v] = Some(t.next);
        t.low[v] = t.next;
        t.next += 1;
        t.stack.push(v);
        t.on[v] = true;
        for k in 0..t.deps[v].len() {
            let w = t.deps[v][k];
            match t.index[w] {
                None => {
                    visit(t, w);
                    t.low[v] = t.low[v].min(t.low[w]);
                }
                Some(iw) if t.on[w] => t.low[v] = t.low[v].min(iw),
                _ => {}
            }
        }
        if Some(t.low[v]) == t.index[v] {
            let mut group = Vec::new();
            loop {
                let w = t.stack.pop().unwrap();
                t.on[w] = false;
                group.push(w);
                if w == v {
                    break;
                }
            }
            if group.len() > 1 || t.deps[v].contains(&v) {
                t.out.push(group);
            }
        }
    }
    let n = deps.len();
    let mut t = T { deps, index: vec![None; n], low: vec![0; n], stack: Vec::new(), on: vec![false; n], next: 0, out: Vec::new() };
    for v in 0..n {
        if t.index[v].is_none() {
            visit(&mut t, v);
        }
    }
    t.out
}

fn check_unshifted_cycles(model: &Model, c: usize, rules: &[Rule], deps: &[Vec<usize>]) -> Res<()> {
    fn visit(i: usize, deps: &[Vec<usize>], state: &mut [u8], path: &mut Vec<usize>) -> Option<Vec<usize>> {
        state[i] = 1;
        path.push(i);
        for &d in &deps[i] {
            if state[d] == 1 {
                let from = path.iter().position(|&x| x == d).unwrap();
                let mut cycle = path[from..].to_vec();
                cycle.push(d);
                return Some(cycle);
            }
            if state[d] == 0 {
                if let Some(cycle) = visit(d, deps, state, path) {
                    return Some(cycle);
                }
            }
        }
        path.pop();
        state[i] = 2;
        None
    }
    let mut state = vec![0u8; rules.len()];
    for i in 0..rules.len() {
        if state[i] == 0 {
            if let Some(cycle) = visit(i, deps, &mut state, &mut Vec::new()) {
                let regions = effective_regions(model, c, rules);
                let mut whys = Vec::new();
                let mut totals = Vec::new();
                for w in cycle.windows(2) {
                    let (x, y) = (w[0], w[1]);
                    if let Some((r, region, bx)) = edge_why(model, c, &rules[x], &regions[x], model, c, &rules[y], &regions[y], None) {
                        let (text, total) = why_text(model, c, r, &region, &bx, &rules[x].name, &rules[y].name, "", None);
                        whys.push(text);
                        totals.extend(total);
                    }
                }
                let names: Vec<&str> = cycle.iter().map(|&x| rules[x].name.as_str()).collect();
                return Err(rule_err(format!("Rules in cube '{}' form a cycle: {}. {}", model.cubes[c].name, names.join(" -> "), whys.join(" ")), vec![],
                                    Some(&fix_text(&totals, false))));
            }
        }
    }
    Ok(())
}

type Total = (String, String, Vec<String>, Option<String>);

fn ref_text(r: &RefDef) -> String {
    match &r.cube_name {
        Some(c) => format!("{c}![{}]", r.content),
        None => format!("[{}]", r.content),
    }
}

/// rules.py _edge_why: the first reference of rule (cube c, calculating boxes) whose cells overlap
/// one of other's boxes (cube rc of read_model), as (ref, region read, box); through a link when
/// given (the link, and the link cube in `model`).
#[allow(clippy::too_many_arguments)]
fn edge_why<'a>(model: &Model, c: usize, rule: &'a Rule, boxes: &[RBox], read_model: &Model, rc: usize, other: &Rule, other_boxes: &[RBox],
                link: Option<(&Value, usize)>) -> Option<(&'a RefDef, RBox, RBox)> {
    for r in &rule.refs {
        if r.held != 0 {
            continue;
        }
        let target = if r.cube_name.is_none() { c } else { r.cube };
        match link {
            None if target != rc => continue,
            Some((_, lc)) if target != lc => continue,
            _ => {}
        }
        for bx in boxes {
            let mut region = read_region(model, c, bx, r, rule.leaf_only());
            if let Some((l, lc)) = link {
                region = link_source_region(l, model, lc, &region, read_model, rc);
            } else {
                let nd = read_model.cubes[rc].dims.len();
                let all_leaves = region.len() == nd
                    && region.iter().all(|(pos, cells)| { let d = read_model.dim(rc, *pos); cells.iter().enumerate().all(|(x, &b)| !b || d.is_leaf(x as u32)) });
                if other.level == "totals_only" && (all_leaves || r.leaves) {
                    continue;
                }
            }
            for ob in other_boxes {
                if overlaps(&region, ob) {
                    return Some((r, region, ob.clone()));
                }
            }
        }
    }
    None
}

/// rules.py _why_text: one step of a cycle, and a fix when the reference (or its link's pins:
/// position in the read cube -> element) reads a total that holds the cells.
#[allow(clippy::too_many_arguments)]
fn why_text(read_model: &Model, rc: usize, r: &RefDef, region: &RBox, bx: &RBox, a: &str, b: &str, through: &str, pins: Option<&HashMap<usize, u32>>) -> (String, Option<Total>) {
    let mut cells = Vec::new();
    let mut found: Vec<Total> = Vec::new();
    let mut positions: Vec<usize> = bx.iter().map(|x| x.0).collect();
    positions.sort();
    for pos in positions {
        let d = read_model.dim(rc, pos);
        let bset = get(bx, pos).unwrap();
        let both: Vec<bool> = match get(region, pos) {
            Some(rset) => bset.iter().zip(rset.iter()).map(|(p, q)| *p && *q).collect(),
            None => bset.to_vec(),
        };
        let Some(x) = both.iter().position(|&v| v) else { continue };
        let x = x as u32;
        cells.push(format!("{}:{}", d.name, d.elements[x as usize].name));
        let pinned = pins.is_some_and(|p| p.contains_key(&pos));
        let over = match pins {
            Some(p) => p.get(&pos).copied(),
            None => r.overrides.iter().find(|o| o.0 == pos).map(|o| o.1),
        };
        {
            if let Some(over) = over.filter(|&o| (o as usize) < d.n() && o != x && !d.is_leaf(o) && d.descendants(o)[x as usize]) {
                fn parts(d: &Dim, e: u32, x: u32) -> Vec<String> {
                    let mut out = Vec::new();
                    for &(ch, _) in &d.elements[e as usize].children {
                        if ch != x {
                            if d.descendants(ch)[x as usize] {
                                out.extend(parts(d, ch, x));
                            } else {
                                out.push(d.elements[ch as usize].name.clone());
                            }
                        }
                    }
                    out
                }
                found.push((d.elements[over as usize].name.clone(), d.elements[x as usize].name.clone(), parts(d, over, x), if pinned { Some(d.name.clone()) } else { None }));
            }
        }
    }
    let whose = if a == b { "cells it calculates itself".to_string() } else { format!("cells that '{b}' calculates") };
    let mut text = format!("'{a}' reads {}{through}, which includes {whose} ({}: {})", ref_text(r), read_model.cubes[rc].name, cells.join(", "));
    let pinned: Vec<String> = found.iter().filter_map(|(n, x, _, p)| p.as_ref().map(|dn| format!("{dn}:{n}, a total that includes {x}"))).collect();
    let plain: Vec<String> = found.iter().filter(|t| t.3.is_none()).map(|(n, x, _, _)| format!("{n} is a total that includes {x}")).collect();
    if !pinned.is_empty() {
        text += &format!("; the link pins {}", pinned.join(", and "));
    }
    if !plain.is_empty() {
        text += &format!("; {}", plain.join(", and "));
    }
    (text + ".", found.into_iter().next())
}

/// rules.py _fix_text: the ways out of a cycle.
fn fix_text(totals: &[Total], links: bool) -> String {
    let mut options = Vec::new();
    if let Some((name, x, parts, pinned)) = totals.first() {
        let mut shown = parts.iter().take(8).cloned().collect::<Vec<_>>().join(", ");
        if parts.len() > 8 {
            shown += &format!(" and {} more", parts.len() - 8);
        }
        let verb = match pinned { Some(dn) => format!("pin the link's {dn} to"), None => "read".to_string() };
        options.push(if parts.is_empty() { format!("{verb} a total in another hierarchy that leaves {x} out") }
                     else { format!("{verb} the other parts of {name} instead ({shown}), or a total in another hierarchy that leaves {x} out") });
    }
    options.push("narrow the rule's target, or the reference, so the cells it reads are not ones it (or a rule it depends on) calculates".to_string());
    options.push("if the value should come from an earlier period, read it with prev() along that dimension, e.g. [Closing, Period:prev(Period)]".to_string());
    if links {
        options.push("change a link's pins so it reads other cells".to_string());
    }
    format!("To fix it: {}.", options.iter().enumerate().map(|(i, o)| format!("({}) {o}", i + 1)).collect::<Vec<_>>().join("; "))
}

// ----- planner: drivers and global ranks --------------------------------------------------------

fn fan(model: &Model, c: usize, rule: &Rule, pos: usize) -> usize {
    let d = model.dim(c, pos);
    match rule.target.iter().find(|t| t.0 == pos) {
        Some((_, cells)) => cells.iter().enumerate().filter(|(x, &b)| b && d.is_leaf(*x as u32)).count(),
        None => d.leaf_ids().len(),
    }
}

/// Positions of the rule's cube a driver cell fans out over (rules.py ref_fan_positions): the
/// dimensions a same-cube reference names; for another cube, every dimension it does not carry.
fn fan_positions(model: &Model, c: usize, r: &RefDef) -> Vec<usize> {
    if r.cube_name.is_none() {
        return r.overrides.iter().map(|o| o.0).chain(r.lookups.iter().map(|l| l.0)).collect();
    }
    let carried: Vec<usize> = r.shared.iter().filter(|s| !r.overrides.iter().any(|o| o.0 == s.0)).map(|s| s.1).collect();
    (0..model.cubes[c].dims.len()).filter(|p| !carried.contains(p)).collect()
}

fn fan_size(model: &Model, c: usize, rule: &Rule, r: &RefDef) -> usize {
    fan_positions(model, c, r).iter().map(|&p| fan(model, c, rule, p)).product()
}

fn existence(name: &str) -> Existence {
    crate::functions::by_name(name).expect("parsed functions are in the registry").existence
}

/// rules.py condition_tree: a reference, or an and/or of parts, with the strength of its kind
/// of reference (2 same cube, 1 another cube); None for constants alone.
enum CondTree {
    Ref(usize),
    Op(bool, Vec<CondTree>), // true: and
}

fn cond_tree(rule: &Rule, node: &Node) -> Option<(u8, CondTree)> {
    match node {
        Node::Num(_) | Node::Element { .. } | Node::Text(_) | Node::Stet | Node::Parent { .. } | Node::Leaves { .. } => None,
        Node::Lookup(x, _) => cond_tree(rule, x),
        Node::TextIs { r, .. } | Node::Date { r, .. } => cond_tree(rule, &Node::Ref(*r)),
        Node::DateCall(_) => unreachable!("typed() makes it a Date"),
        Node::Ref(i) => {
            let strength = if rule.refs[*i].cube_name.is_none() { 2 } else { 1 };
            // A reference with lookups (4b.3a) needs its lookups' text as well as its own cell;
            // the lookups come first (rules.py condition_tree).
            let mut inner: Vec<CondTree> = rule.refs[*i].lookups.iter().filter_map(|l| cond_tree(rule, &l.1)).map(|t| t.1).collect();
            if inner.is_empty() {
                return Some((strength, CondTree::Ref(*i)));
            }
            inner.push(CondTree::Ref(*i));
            Some((strength, CondTree::Op(true, inner)))
        }
        Node::Neg(x) => cond_tree(rule, x),
        Node::Call(f, a) if existence(f) == Existence::First => cond_tree(rule, &a[0]),
        Node::Call(f, _) if existence(f) == Existence::Never => None,
        _ => {
            let parts: Vec<&Node> = match node {
                Node::Bin(_, l, r) => vec![l, r],
                Node::Call(f, a) if existence(f) == Existence::Branches => a[1..].iter().collect(),
                Node::Call(_, a) => a.iter().collect(),
                _ => unreachable!(),
            };
            let sides: Vec<(u8, CondTree)> = parts.iter().filter_map(|p| cond_tree(rule, p)).collect();
            let Some(strongest) = sides.iter().map(|s| s.0).max() else {
                // if(condition, 1, 0): no branch reads a cell, so the condition decides.
                return match node {
                    Node::Call(f, a) if existence(f) == Existence::Branches => cond_tree(rule, &a[0]),
                    _ => None,
                };
            };
            let mut kept: Vec<CondTree> = sides.into_iter().filter(|s| s.0 == strongest).map(|s| s.1).collect();
            if kept.len() == 1 {
                return Some((strongest, kept.pop().unwrap()));
            }
            let all = match node {
                Node::Bin(op, _, _) => *op == '*',
                Node::Call(f, _) => existence(f) == Existence::All,
                _ => false,
            };
            Some((strongest, CondTree::Op(all, kept)))
        }
    }
}

/// rules.py tree_drivers: an and needs one part's drivers (the cheapest fan, the first on a tie),
/// an or every part's.
fn tree_drivers(model: &Model, c: usize, rule: &Rule, t: &CondTree) -> Vec<usize> {
    match t {
        CondTree::Ref(i) => vec![*i],
        CondTree::Op(and, parts) => {
            let lists: Vec<Vec<usize>> = parts.iter().map(|p| tree_drivers(model, c, rule, p)).collect();
            if !*and {
                return lists.into_iter().flatten().collect();
            }
            let cost = |refs: &Vec<usize>| -> usize { refs.iter().map(|&i| fan_size(model, c, rule, &rule.refs[i])).sum() };
            let mut best = 0;
            for (k, r) in lists.iter().enumerate() {
                if cost(r) < cost(&lists[best]) {
                    best = k;
                }
            }
            lists[best].clone()
        }
    }
}

/// incremental.py _choose_drivers: references such that a non-empty result needs one of them
/// non-empty (same-cube ones, else other cubes'); None for a rule of constants alone.
fn drivers(model: &Model, c: usize, rule: &Rule, node: &Node) -> Option<Vec<usize>> {
    // A held input makes the cell (4b.2c).
    cond_tree(rule, node).map(|t| tree_drivers(model, c, rule, &t.1).into_iter().chain(rule.stet_ref).collect())
}

/// 1234567 as "1,234,567" (Python's {n:,}).
fn commas(n: usize) -> String {
    let digits = n.to_string();
    let mut out = String::new();
    for (i, ch) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

/// rules.py _check_fan: a rule driven by other cubes, or of constants alone, refused past the
/// model's max_rule_fan_cells (4b.0).
fn check_fan(model: &Model, c: usize, rule: &Rule) -> Res<()> {
    if rule.level == "totals_only" {
        return Ok(());
    }
    let limit = model.settings.get("max_rule_fan_cells").and_then(|v| v.as_u64()).unwrap_or(100_000) as usize;
    let found = cond_tree(rule, &rule.expr);
    if found.as_ref().is_some_and(|f| f.0 == 2) {
        return Ok(());
    }
    let nd = model.cubes[c].dims.len();
    let size = |ps: &[usize]| -> usize { ps.iter().map(|&p| fan(model, c, rule, p)).product() };
    let spell = |ps: &[usize]| -> String { ps.iter().map(|&p| model.dim(c, p).name.clone()).collect::<Vec<_>>().join(" x ") };
    let wide: Vec<usize> = (0..nd).filter(|&p| fan(model, c, rule, p) > 1).collect();
    let Some((_, tree)) = found else {
        let all: Vec<usize> = (0..nd).collect();
        let n = size(&all);
        if n > limit {
            return Err(rule_err(format!("Rule '{}' reads no cells, so it would calculate every cell of its target: {} cells ({}), over this model's limit of {} (its max_rule_fan_cells setting).",
                                        rule.name, commas(n), spell(&wide), commas(limit)), vec![],
                                Some("Narrow the rule's target, or multiply by a cell that says where the rule applies, such as a flag in another cube.")));
        }
        return Ok(());
    };
    for i in tree_drivers(model, c, rule, &tree) {
        let r = &rule.refs[i];
        let ps = fan_positions(model, c, r);
        let n = size(&ps);
        if n > limit {
            let shown: Vec<usize> = ps.iter().copied().filter(|&p| fan(model, c, rule, p) > 1).collect();
            return Err(rule_err(format!("In rule '{}', each cell of cube '{}' would make up to {} cells ({}), over this model's limit of {} (its max_rule_fan_cells setting).",
                                        rule.name, model.cubes[r.cube].name, commas(n), spell(&shown), commas(limit)), vec![],
                                Some("Name elements for those dimensions in the rule's target or the reference, read a cube that shares more of this cube's dimensions, or raise settings.max_rule_fan_cells.")));
        }
    }
    Ok(())
}

fn ranks(model: &Model) -> HashMap<(usize, usize), usize> {
    let mut keys: Vec<(usize, usize)> = Vec::new();
    let mut deps: HashMap<(usize, usize), Vec<(usize, usize)>> = HashMap::new();
    for (c, cube) in model.cubes.iter().enumerate() {
        let same = rule_dependencies(model, c, &cube.rules);
        for (ri, rule) in cube.rules.iter().enumerate() {
            let key = (c, ri);
            keys.push(key);
            let mut list: Vec<(usize, usize)> = same[ri].iter().map(|&o| (c, o)).collect();
            for r in &rule.refs {
                if r.cube_name.is_none() {
                    continue;
                }
                let other = r.cube;
                let region: Vec<(usize, Cells)> = r.overrides.iter().map(|&(p, e)| (p, model.dim(other, p).descendants(e))).collect();
                for (ti, t) in model.cubes[other].rules.iter().enumerate() {
                    if region.iter().all(|(p, s)| get(&t.target, *p).map_or(true, |ts| !disjoint(s, ts))) {
                        list.push((other, ti));
                    }
                }
            }
            deps.insert(key, list);
        }
    }
    let mut order = HashMap::new();
    let mut seen = std::collections::HashSet::new();
    fn visit(k: (usize, usize), deps: &HashMap<(usize, usize), Vec<(usize, usize)>>, seen: &mut std::collections::HashSet<(usize, usize)>,
             order: &mut HashMap<(usize, usize), usize>) {
        if !seen.insert(k) {
            return;
        }
        for &d in &deps[&k] {
            visit(d, deps, seen, order);
        }
        let n = order.len();
        order.insert(k, n);
    }
    for k in keys {
        visit(k, &deps, &mut seen, &mut order);
    }
    order
}

// ----- output ----------------------------------------------------------------------------------

fn expr_json(model: &Model, c: usize, n: &Node) -> Value {
    let expr_json = |x: &Node| expr_json(model, c, x);
    match n {
        Node::Num(t) => json!({"t": "num", "v": decimal_text(t)}),
        Node::Ref(i) => json!({"t": "ref", "i": i}),
        Node::Bin(op, l, r) => json!({"t": "bin", "op": op.to_string(), "l": expr_json(l), "r": expr_json(r)}),
        Node::Neg(x) => json!({"t": "neg", "x": expr_json(x)}),
        Node::Call(f, a) => json!({"t": "call", "f": f, "a": a.iter().map(|x| expr_json(x)).collect::<Vec<_>>()}),
        Node::Element { pos, eid, .. } => json!({"t": "elem", "p": pos, "e": eid}),
        Node::Stet => json!({"t": "stet"}),
        Node::Parent { pos, func, offset, .. } => {
            let d = model.dim(c, *pos);
            if *func == "parent" {
                // the parent in definition order (model.py Element.parents[0])
                let of: Vec<Value> = (0..d.n() as u32).filter_map(|e| d.elements[e as usize].parents.first().map(|p| json!([e, p.0]))).collect();
                return json!({"t": "parent", "p": pos, "of": of});
            }
            // prev and next (4b.4; rules.py Parent.fill): neighbours at the same level, in id order
            fn level(d: &Dim, e: u32) -> usize {
                d.elements[e as usize].children.iter().map(|c| level(d, c.0) + 1).max().unwrap_or(0)
            }
            let mut by_level: std::collections::BTreeMap<usize, Vec<u32>> = Default::default();
            for e in 0..d.n() as u32 {
                by_level.entry(level(d, e)).or_default().push(e);
            }
            let step: i64 = if *func == "prev" { -(*offset as i64) } else { *offset as i64 };
            let mut of: Vec<(u32, u32)> = Vec::new();
            for ids in by_level.values() {
                for (k, &e) in ids.iter().enumerate() {
                    let j = k as i64 + step;
                    if j >= 0 && (j as usize) < ids.len() {
                        of.push((e, ids[j as usize]));
                    }
                }
            }
            of.sort();
            json!({"t": "parent", "p": pos, "of": of.iter().map(|(a, b)| json!([a, b])).collect::<Vec<_>>(), "f": func, "n": offset})
        }
        Node::Lookup(x, p) => json!({"t": "lookup", "x": expr_json(x), "p": p}),
        Node::TextIs { r, text, negate } => json!({"t": "text_is", "i": r, "v": text, "neg": negate}),
        Node::Date { r, explicit } => json!({"t": "date", "i": r, "explicit": explicit}),
        Node::Leaves { f, r, pos } => json!({"t": "leaves", "f": f, "i": r, "p": pos}),
        Node::DateCall(_) => unreachable!("typed() makes it a Date"),
        Node::Text(_) => unreachable!("typed() resolves every quoted name"),
    }
}

fn materialise(model: &Model, c: usize, rule: &Rule) -> bool {
    if rule.level == "totals_only" {
        return false; // calculates no leaf cells
    }
    // A target with no leaf (a rule "for all" on a total only, Nov 29) calculates no leaf cells.
    let coord: Option<Vec<u32>> = (0..model.cubes[c].dims.len())
        .map(|p| {
            let d = model.dim(c, p);
            match rule.target.iter().find(|t| t.0 == p) {
                Some((_, cells)) => (0..d.n() as u32).find(|&x| cells[x as usize] && d.is_leaf(x)),
                None => d.leaf_ids().first().copied(),
            }
        })
        .collect();
    coord.is_some_and(|coord| !model.cell_type(c, &coord).float)
}

fn cube_scale(model: &Model, c: usize) -> u32 {
    let cube = &model.cubes[c];
    let mut s = 2.max(cube.default_type.scale);
    for &p in &cube.type_dims {
        for e in &model.dim(c, p).elements {
            if let Some(t) = e.ntype.filter(|t| !t.float) {
                s = s.max(t.scale);
            }
        }
    }
    s
}

fn default_views(model: &Model, c: usize) -> Vec<Value> {
    let cube = &model.cubes[c];
    if cube.kind == "attribute" {
        return vec![]; // every element is its own cell there: nothing is summed
    }
    let nd = cube.dims.len();
    let trees: Vec<Vec<(String, u32)>> =
        (0..nd).map(|p| { let d = model.dim(c, p); d.view_hierarchies().into_iter().filter(|(_, r)| d.is_tree(*r)).collect() }).collect();
    let keep_leaf: Vec<bool> =
        (0..nd).map(|p| cube.type_dims.contains(&p) || trees[p].is_empty() || model.dim(c, p).name.to_lowercase() == "time").collect();
    let levels = |special: Option<(usize, Value)>| -> Vec<Value> {
        (0..nd)
            .map(|p| match &special {
                Some((sp, v)) if *sp == p => v.clone(),
                _ if keep_leaf[p] => json!({"kind": "leaf"}),
                _ => json!({"kind": "depth", "hierarchy": trees[p][0].0, "depth": 0}),
            })
            .collect()
    };
    let mut views = vec![json!({"name": "summary", "levels": levels(None)})];
    for p in (0..nd).filter(|&p| !keep_leaf[p]) {
        let d = model.dim(c, p);
        for (h, root) in &trees[p] {
            let depth = d.hierarchy_depth(*root);
            let mid = if depth > 1 { 1.max(depth / 2) } else { 0 };
            views.push(json!({"name": format!("{}/{h}@{mid}", d.name),
                              "levels": levels(Some((p, json!({"kind": "depth", "hierarchy": h, "depth": mid}))))}));
        }
    }
    views
}

pub fn export_model(model: &Model) -> Value {
    let dims: Vec<Value> = model
        .dims
        .iter()
        .map(|d| {
            json!({
                "name": d.name,
                "hierarchies": d.hierarchies.iter().map(|(h, r)| json!({"name": h, "root": r})).collect::<Vec<_>>(),
                "elements": d.elements.iter().map(|e| {
                    let mut x = json!({
                        "name": e.name, "type": e.ntype.map(NT::json), "hierarchy": e.hierarchy,
                        "children": e.children.iter().map(|(c, w)| json!([c, w.to_json()])).collect::<Vec<_>>(),
                    });
                    if e.deleted {
                        x["deleted"] = json!(true);
                    }
                    x
                }).collect::<Vec<_>>(),
            })
        })
        .collect();
    json!({"model": model.name, "dims": dims, "cubes": export_cubes(model)})
}

/// export_cubes: one compiled rule as the engine reads it (model.rs XRule).
fn rule_export(model: &Model, c: usize, rule: &Rule, rank: usize, materialise: bool) -> Value {
    let drv = drivers(model, c, rule, &rule.expr).unwrap_or_default();
                    let mut target: Vec<(usize, Vec<u32>)> =
                        rule.target.iter().map(|(p, cells)| (*p, (0..cells.len() as u32).filter(|&x| cells[x as usize]).collect())).collect();
                    target.sort_by_key(|t| t.0);
                    let mut j = json!({
                        "name": rule.name,
                        "level": rule.level,
                        "materialise": materialise,
                        "rank": rank,
                        "target": target.iter().map(|(p, ids)| json!([p, ids])).collect::<Vec<_>>(),
                        "refs": rule.refs.iter().map(|r| {
                            let mut ov = r.overrides.clone();
                            ov.sort();
                            let mut j = json!({"cube": r.cube, "same_cube": r.cube_name.is_none(),
                                   "overrides": ov.iter().map(|(p, e)| json!([p, e])).collect::<Vec<_>>(),
                                   "shared": r.shared.iter().map(|(a, b)| json!([a, b])).collect::<Vec<_>>()});
                            if r.held != 0 {
                                j["held"] = json!(r.held);
                            }
                            if r.attr_of.is_some() {
                                j["attr"] = json!(true); // attr(Dim, "Attribute"), as explain writes it
                            }
                            if !r.lookups.is_empty() {
                                j["lookups"] = json!(r.lookups.iter().map(|(p, n)| json!([p, expr_json(model, c, n)])).collect::<Vec<_>>());
                            }
                            j
                        }).collect::<Vec<_>>(),
                        "drivers": (0..rule.refs.len()).filter(|i| drv.contains(i)).collect::<Vec<_>>(),
                        "expr": expr_json(model, c, &rule.expr),
                        "text": rule.text,
                    });
                    if let Some(i) = rule.stet_ref {
                        j["stet_ref"] = json!(i);
                    }
                    j
}

/// export_model's cubes: what a structure step compares to find the rules that changed.
pub fn export_cubes(model: &Model) -> Value {
    let rank = ranks(model);
    let cubes: Vec<Value> = model
        .cubes
        .iter()
        .enumerate()
        .map(|(c, cube)| {
            let rules: Vec<Value> = cube
                .rules
                .iter()
                .enumerate()
                .map(|(ri, rule)| rule_export(model, c, rule, rank[&(c, ri)], materialise(model, c, rule)))
                .collect();
            let mut j = json!({
                "name": cube.name, "kind": cube.kind, "of": cube.of, "dims": cube.dims, "type_dims": cube.type_dims, "default_type": cube.default_type.json(),
                "scale": cube_scale(model, c), "rules": rules, "views": default_views(model, c),
            });
            // Security step 4b: the cube's rights rules, evaluated by the engine from the committed base.
            let rights: Vec<Value> = model.rights_rules.iter().filter(|r| r.cube == c).map(|r| json!({
                "role": r.role,
                "slice": r.slice.iter().map(|(p, inside)| json!([p, (0..inside.len() as u32).filter(|&e| inside[e as usize]).collect::<Vec<_>>()])).collect::<Vec<_>>(),
                "depends": r.depends,
                "deciders": r.deciders,
                "rule": rule_export(model, c, &r.rule, 0, false),
            })).collect();
            if !rights.is_empty() {
                j["rights"] = json!(rights);
            }
            if !cube.added_at.is_empty() {
                j["added_at"] = json!(cube.added_at.iter().filter_map(|(p, el)| model.dims[cube.dims[*p]].element_id(el).map(|e| (*p, e))).collect::<Vec<_>>());
            }
            if !cube.removed_at.is_empty() {
                j["removed_at"] = json!(cube.removed_at);
            }
            j
        })
        .collect();
    Value::Array(cubes)
}

/// The engine's model, as Model::from_text makes it of export_model, without the dimensions' JSON:
/// a dimension may hold a million elements. `cubes`: export_cubes.
pub fn runtime_model(model: &Model, cubes: &Value) -> Result<crate::model::Model, String> {
    use crate::model::{XDim, XElem, XHier, XType};
    let dims = model.dims.iter().map(|d| XDim {
        name: d.name.clone(),
        hierarchies: d.hierarchies.iter().map(|(h, r)| XHier { name: h.clone(), root: *r }).collect(),
        elements: d.elements.iter().map(|e| XElem {
            name: e.name.clone(),
            ty: e.ntype.map(|t| XType { kind: t.kind().into(), scale: t.scale }),
            children: e.children.iter().map(|&(c, w)| (c, w.exported())).collect(),
            deleted: e.deleted,
        }).collect(),
        distinct: d.names_distinct(),
    }).collect();
    crate::model::Model::from_parts(dims, cubes)
}

/// What the server shows, as Meta::from_value makes it of export_api, without the elements' JSON.
pub fn meta_of(model: &Model) -> Result<crate::meta::Meta, String> {
    use crate::meta::{ElemMeta, Meta};
    let weighted = |list: &[(u32, W)]| list.iter().map(|&(e, w)| w.exported().to_q().map(|q| (e, q))).collect::<Result<Vec<_>, _>>();
    let mut elements = Vec::with_capacity(model.dims.len());
    for d in &model.dims {
        let mut list = Vec::with_capacity(d.elements.len());
        for e in &d.elements {
            let unit = match &e.unit {
                Value::Null => None,
                Value::String(s) => Some(s.clone()),
                _ => return Meta::from_value(export_api(model)), // which explains
            };
            list.push(ElemMeta {
                name: e.name.clone(), description: e.description.clone(), unit, ntype: e.ntype.map(NT::name), format: e.format.clone(), aliases: e.aliases.clone(),
                hierarchy: e.hierarchy.clone(), children: weighted(&e.children)?, parents: weighted(&e.parents)?, deleted: e.deleted,
            });
        }
        elements.push(list);
    }
    Meta::from_parts(api_json(model, false), elements)
}

pub fn export_api(model: &Model) -> Value {
    api_json(model, true)
}

fn api_json(model: &Model, with_elements: bool) -> Value {
    let mut out = json!({
        "name": model.name,
        "description": model.description,
        "settings": model.settings,
        "dimensions": model.dims.iter().enumerate().map(|(di, d)| {
          let mut m = json!({
            "name": d.name,
            "description": d.description,
            "hierarchies": d.hierarchies.iter().map(|(h, r)| json!([h, r])).collect::<Vec<_>>(),
            "default": d.default,
          });
          if let Some(a) = &d.display_alias {
            m["display_alias"] = json!(a);
          }
          if let Some(e) = d.closed_through {
            m["closed_through"] = json!(e);
          }
          if !d.attr_deleted.is_empty() {
            m["deleted_attributes"] = json!(d.attributes.iter().filter(|a| d.attr_deleted.contains(&normalise(&a.0))).map(|a| a.0.clone()).collect::<Vec<_>>());
          }
          if !d.attr_descriptions.is_empty() {
            m["attribute_descriptions"] = Value::Object(d.attr_descriptions.iter().map(|(n, t)| (n.clone(), json!(t))).collect());
          }
          if !d.attributes.is_empty() {
            m["attributes"] = json!(d.attributes.iter().map(|(n, k, t)| json!([n, k, if k == "numeric" { json!(t.name()) } else { Value::Null }])).collect::<Vec<_>>());
          }
          m["elements"] = json!(d.elements.iter().filter(|_| with_elements).map(|e| {
              let mut x = json!({
                "name": e.name, "description": e.description, "unit": e.unit,
                "type": e.ntype.map(NT::name), "aliases": e.aliases, "hierarchy": e.hierarchy,
                "children": e.children.iter().map(|(c, w)| json!([c, w.to_json()])).collect::<Vec<_>>(),
                "parents": e.parents.iter().map(|(p, w)| json!([p, w.to_json()])).collect::<Vec<_>>(),
              });
              if let Some(f) = &e.format {
                  x["format"] = json!(f);
              }
              if e.deleted {
                  x["deleted"] = json!(true);
              }
              x
            }).collect::<Vec<_>>());
          m["subsets"] = json!(model.subsets[di].iter().enumerate().map(|(i, v)| {
              let mut v = v.clone();
              if model.rule_subsets.lock().unwrap_or_else(|p| p.into_inner()).contains(&(di, i)) {
                  v["in_rules"] = json!(true);
              }
              v
          }).collect::<Vec<_>>());
          if d.deleted {
              m["deleted"] = json!(true);
          }
          m
        }).collect::<Vec<_>>(),
        "cubes": model.cubes.iter().map(|c| {
            let mut m = json!({"name": c.name, "kind": c.kind});
            if let Some(of) = c.of {
                m["of"] = json!(if c.kind == "input" { &model.cubes[of].name } else { &model.dims[of].name });
            }
            if let Some(source) = &c.source {
                m["of"] = json!(source);
            }
            for (k, v) in [("description", json!(c.description)), ("dims", json!(c.dims)), ("type_dims", json!(c.type_dims)),
                           ("default_type", json!(c.default_type.name())), ("rules", json!(c.rules.iter().map(|r| r.text.clone()).collect::<Vec<_>>()))] {
                m[k] = v;
            }
            if let Some(f) = &c.default_format {
                m["default_format"] = json!(f);
            }
            if c.rules.iter().any(|r| r.description.is_some()) {
                m["rule_descriptions"] = json!(c.rules.iter().map(|r| r.description.clone()).collect::<Vec<_>>());
            }
            if c.deleted {
                m["deleted"] = json!(true);
            }
            if !c.order.is_empty() {
                m["order"] = json!(c.order);
            }
            m
        }).collect::<Vec<_>>(),
    });
    if !model.links.is_empty() {
        out["links"] = json!(model.links);
    }
    if !model.rights_rules.is_empty() {
        // Security step 4a: the rights rules as describe_model lists them, with what each varies over.
        out["rights"] = json!(model.rights_rules.iter().map(|r| {
            let dims = &model.cubes[r.cube].dims;
            let mut m = Map::new();
            m.insert("role".into(), json!(r.role));
            m.insert("cube".into(), json!(model.cubes[r.cube].name));
            if !r.slice_names.is_empty() {
                m.insert("slice".into(), Value::Object(r.slice_names.iter().map(|(d, e)| (d.clone(), json!(e))).collect()));
            }
            m.insert("rule".into(), json!(r.text));
            if !r.deciders.is_empty() {
                m.insert("deciders".into(), json!(r.deciders));
            }
            m.insert("varies_over".into(), json!(r.depends.iter().map(|&p| &model.dims[dims[p]].name).collect::<Vec<_>>()));
            Value::Object(m)
        }).collect::<Vec<_>>());
    }
    out
}

/// Compile MODEL_DIR into OUT (default MODEL_DIR/engine): model.json, api.json and each cube's
/// data from MODEL_DIR/data/<Cube>.csv. Refuses to overwrite a directory holding commits
/// (state.json, commits.log) unless `discard_commits`, which deletes them.
/// An attribute cube's values (the model document's, then data/<Dimension>.attributes.csv:
/// element, attribute, value; later rows win, an empty value clears) as its engine files:
/// numbers in <Cube>.bin, text in <Cube>.text (export.py _export_attributes).
fn write_attributes(model: &Model, ci: usize, values: &[(Vec<u32>, AttrVal)], model_dir: &Path, out: &Path) -> Result<Value, String> {
    let cube = &model.cubes[ci];
    let (dim, adim) = (&model.dims[cube.dims[0]], &model.dims[cube.dims[1]]);
    let mut cells: std::collections::BTreeMap<Vec<u32>, AttrVal> = values.iter().cloned().collect();
    let file = model_dir.join("data").join(format!("{}.attributes.csv", dim.name));
    let mut rows = 0;
    if file.exists() {
        let fname = file.file_name().unwrap().to_string_lossy().to_string();
        let text = std::fs::read_to_string(&file).map_err(|e| format!("{}: {e}", file.display()))?;
        let mut records = crate::load::csv_records(&text).into_iter();
        let mut header = Vec::new();
        crate::load::split_csv(records.next().unwrap_or(""), &mut header);
        let col = |n: &str| header.iter().position(|h| h.trim().to_lowercase() == n);
        let missing: Vec<&str> = ["element", "attribute", "value"].into_iter().filter(|c| col(c).is_none()).collect();
        if !missing.is_empty() {
            return Err(format!("{fname} is missing columns: {}.", missing.join(", ")));
        }
        let (ce, ca, cv) = (col("element").unwrap(), col("attribute").unwrap(), col("value").unwrap());
        let mut fields = Vec::new();
        for (n, line) in records.filter(|l| !l.trim().is_empty()).enumerate() {
            let n = n + 1;
            crate::load::split_csv(line, &mut fields);
            let get = |i: usize| fields.get(i).cloned().unwrap_or_default();
            let (element, attribute, raw) = (get(ce), get(ca), get(cv));
            let eid = dim.resolve(&element).map_err(|e| format!("Row {n} of {fname}: {}", e.problem))?;
            let aid = adim.resolve(&attribute).map_err(|e| format!("Row {n} of {fname}: {}", e.problem))?;
            let nt = dim.attributes[aid as usize].2;
            let where_ = format!("Row {n} of {fname} ({element}, {attribute})");
            match check_attribute(&Value::String(raw), nt, &dim.attributes[aid as usize].1, &where_).map_err(|e| e.problem)? {
                Some(v) => cells.insert(vec![eid, aid], v),
                None => cells.remove(&vec![eid, aid]),
            };
            rows += 1;
        }
        let texts: Vec<(Vec<u32>, String)> =
            cells.iter().filter_map(|(k, v)| if let AttrVal::Text(s) = v { Some((k.clone(), s.clone())) } else { None }).collect();
        let kinds: Vec<(String, String)> = dim.attr_kinds();
        if let Some((problem, _)) = alias_problem(&dim.name, &kinds, &|k| dim.by_name.get(k).copied(), &|e| dim.elements[e as usize].name.clone(), &texts) {
            return Err(format!("{fname}: {problem}"));
        }
    }
    let packer = crate::key::Packer::new(&[dim.n(), adim.n()]);
    let mut nums: Vec<(u128, i64)> = Vec::new();
    let mut texts: std::collections::BTreeMap<Vec<u32>, String> = Default::default();
    for (k, v) in &cells {
        match v {
            AttrVal::Num(q) => {
                let nt = dim.attributes[k[1] as usize].2;
                let store = nt.scale.max(2);
                use crate::key::Key;
                nums.push((u128::pack(&packer, k), (*q * 10i128.pow(store - nt.scale)) as i64));
            }
            AttrVal::Text(s) => {
                texts.insert(k.clone(), s.clone());
            }
        }
    }
    crate::segments::remove_all(out, &cube.name); // a new attribute cube's files start here
    crate::load::write_bin(&out.join(format!("{}.bin", cube.name)), 2, cube_scale(model, ci), &packer, &nums)?;
    crate::text::write_file(&out.join(format!("{}.text", cube.name)), &texts)?;
    Ok(json!({"cube": cube.name, "attribute_rows": rows, "cells_after": cells.len()}))
}

pub fn compile_dir(model_dir: &Path, out: Option<PathBuf>, discard_commits: bool) -> Result<Value, Value> {
    let start = std::time::Instant::now();
    // a rename cut short ends first: it also writes the model.json read below
    crate::persist::finish_rename(&out.clone().unwrap_or_else(|| model_dir.join("engine"))).map_err(|e| json!({"error": "IOError", "problem": e}))?;
    let path = if model_dir.is_dir() { model_dir.join("model.json") } else { model_dir.to_path_buf() };
    let text = std::fs::read_to_string(&path).map_err(|e| json!({"error": "IOError", "problem": format!("{}: {e}", path.display())}))?;
    let doc: Value = serde_json::from_str(&text).map_err(|e| json!({"error": "JSONError", "problem": format!("{}: {e}", path.display())}))?;
    let model = parse_model(&doc).map_err(|e| e.to_json())?;
    let compile_secs = start.elapsed().as_secs_f64();
    let out = out.unwrap_or_else(|| model_dir.join("engine"));
    std::fs::create_dir_all(&out).map_err(|e| json!({"error": "IOError", "problem": e.to_string()}))?;
    let _lock = crate::persist::lock(&out).map_err(|e| json!({"error": "IOError", "problem": e}))?;
    let (version, pending) = crate::persist::pending_commits(&out);
    let list_err = |e: String| json!({"error": "IOError", "problem": e});
    if version > 0 || pending > 0 {
        if !discard_commits {
            return compile_keeping(model_dir, &out, &doc, &model, version + pending as u64, start, compile_secs);
        }
        crate::log::event(crate::log::Level::Warn, "commits_discarded", json!({"dir": out.display().to_string(), "version": version + pending as u64,
                                                                                 "problem": "--discard-commits: committed changes not in the model's data files were deleted"}));
        crate::manifest::clear(&out).map_err(list_err)?; // the files that go below are not missing
        for f in [crate::persist::STATE, crate::persist::LOG, crate::persist::SOURCE_VERSION] {
            let _ = std::fs::remove_file(out.join(f));
        }
        crate::segments::remove_every(&out); // committed changes too
    } else {
        crate::manifest::clear(&out).map_err(list_err)?;
    }
    // Until this is done, what is here would open as a model with empty cubes (persist::whole).
    crate::integrity::write_json(&out.join(crate::persist::COMPILING), b"{}".to_vec()).map_err(list_err)?;
    let write = |name: &str, v: &Value| crate::integrity::write_json(&out.join(name), serde_json::to_vec(v).unwrap()).map_err(|e| json!({"error": "IOError", "problem": e}));
    write("model.json", &export_model(&model))?;
    write("source.json", &doc)?;
    write("api.json", &export_api(&model))?;
    let mut data = Vec::new();
    for cube in &model.cubes {
        let csv = model_dir.join("data").join(format!("{}.csv", cube.name));
        let parquet = model_dir.join("data").join(format!("{}.parquet", cube.name));
        // Parquet first, as the Python exporter prefers it.
        let source = if parquet.exists() { Some(parquet.clone()) } else if csv.exists() { Some(csv.clone()) } else { None };
        if let Some(source) = source {
            let report = crate::load::load(&out, &cube.name, &source, true, false, false, Some('.')).map_err(|e| json!({"error": "DataError", "problem": e}))?;
            data.push(report);
            crate::persist::crash_point("compile-cube");
        } else {
            let _ = std::fs::remove_file(out.join(format!("{}.bin", cube.name)));
            let _ = std::fs::remove_file(out.join(format!("{}.text", cube.name)));
            crate::segments::remove_all(&out, &cube.name);
        }
    }
    for (ci, values) in &model.attr_data {
        let report = write_attributes(&model, *ci, values, model_dir, &out).map_err(|e| json!({"error": "DataError", "problem": e}))?;
        data.push(report);
    }
    crate::manifest::start(&out, out.join(crate::persist::STATE).exists()).map_err(list_err)?;
    crate::persist::crash_point("compile-done");
    crate::persist::clear_mark(&out, crate::persist::COMPILING).map_err(list_err)?;
    let mut report = json!({"model": model.name, "out": out.display().to_string(), "compile_seconds": compile_secs, "data": data,
                            "seconds": start.elapsed().as_secs_f64()});
    if model.format == 0 {
        report["warnings"] = json!([FORMAT_0_WARNING]);
    }
    Ok(report)
}

// ----- compiling into a directory that holds commits (stage plan 8a.2, F10) --------------------

fn data_err(problem: impl std::fmt::Display) -> Value {
    json!({"error": "DataError", "problem": problem.to_string()})
}

/// The data file a model directory gives for a cube: Parquet first, as the Python exporter prefers.
fn data_file(model_dir: &Path, cube: &str) -> Option<PathBuf> {
    let parquet = model_dir.join("data").join(format!("{cube}.parquet"));
    let csv = model_dir.join("data").join(format!("{cube}.csv"));
    if parquet.exists() { Some(parquet) } else if csv.exists() { Some(csv) } else { None }
}

/// `niisa compile` into an engine directory holding commits: an additive change keeps them.
/// The model compiles with the directory's ledger, so every id the data files, the commit log
/// and history use stays valid. Existing cubes keep the directory's data (the model's data
/// files for them are not loaded); new cubes load theirs; attribute values for new elements and
/// new attributes are added. Everything is checked before anything is written; the model files
/// go first and state.json's model stamp last, so running compile again finishes an interrupted one.
fn compile_keeping(model_dir: &Path, out: &Path, doc: &Value, fresh: &Model, commits: u64, start: std::time::Instant, compile_secs: f64)
                   -> Result<Value, Value> {
    use crate::key::Key;
    crate::segments::tidy(out).map_err(|e| json!({"error": "IOError", "problem": e}))?; // the lock is held
    let read_json = |name: &str| -> Result<Value, Value> {
        crate::integrity::read_json(&out.join(name)).map_err(|e| json!({"error": "IOError", "problem": e}))
    };
    if !out.join("source.json").exists() {
        return Err(json!({"error": "DataError",
            "problem": format!("{} holds committed changes (version {commits}) but not the model document they were made with (source.json), so the change cannot be checked", out.display()),
            "suggestion": "Export them first (niisa dump DIR CUBE OUT.csv for each cube) and add them to the model's data, or compile with --discard-commits to drop them."}));
    }
    // The document and ledger the commits stand on: source.json with the structure changes
    // committed through MCP (8a.3, 8a.4), so the new document must keep those too.
    let recovered_doc = crate::persist::recover_with(out, false).map_err(data_err)?;
    let (current, names) = match crate::persist::current_structure(out, &recovered_doc.doc.structure).map_err(data_err)? {
        Some((d, l)) => (d, l),
        None => (read_json("source.json")?, ledger::ledger_of(&read_json("model.json")?)),
    };
    let old = parse_model_with(&current, Some(&names)).map_err(|e| json!({"error": "DataError",
        "problem": format!("The model document {} keeps (source.json) no longer compiles: {}", out.display(), e.problem),
        "suggestion": "Compile with --discard-commits to start over without the commits."}))?;
    ledger::check_additive(&old, fresh).map_err(|e| e.to_json())?;
    let model = parse_model_with(doc, Some(&names)).map_err(|e| e.to_json())?;
    let model_json = export_model(&model);
    let api_json = export_api(&model);
    let runtime = crate::model::Model::from_text(&model_json.to_string()).map_err(data_err)?;
    let old_cubes = names["cubes"].as_array().map_or(0, |a| a.len());
    let old_count = |di: usize| -> usize {
        names["dimensions"].as_array().into_iter().flatten()
            .find(|d| d["name"].as_str().is_some_and(|n| normalise(n) == normalise(&model.dims[di].name)))
            .and_then(|d| d["elements"].as_array()).map_or(0, |a| a.len())
    };
    let recovered = crate::persist::recover_with(out, false).map_err(data_err)?;
    let (changes, text_changes) = crate::persist::overrides(out, &runtime, &recovered.records).map_err(data_err)?;
    let keep_all = |ci: usize| -> Vec<Vec<bool>> { (0..runtime.ndims(ci)).map(|p| vec![true; runtime.dim(ci, p).n()]).collect() };

    // Rules may change, but none may come to calculate a cell that holds a committed input.
    let mut clashes = Vec::new();
    let mut clash_count = 0usize;
    for ci in 0..old_cubes.min(runtime.cubes.len()) {
        if runtime.cubes[ci].rules.is_empty() {
            continue;
        }
        let keep = keep_all(ci);
        let mut coords: std::collections::BTreeSet<Vec<u32>> =
            crate::load::stored_cells(out, &runtime, ci, &keep).map_err(data_err)?.into_iter().map(|c| c.0).collect();
        for (c, v) in &changes[ci] {
            if *v == 0 { coords.remove(c); } else { coords.insert(c.clone()); }
        }
        coords.extend(crate::load::stored_text(out, &runtime, ci, &keep, &text_changes[ci]).map_err(data_err)?.into_keys());
        for c in &coords {
            // A rule that stets holds the input (4b.2c), so it is no clash.
            if let Some(ri) = runtime.winning(ci, c, runtime.is_leaf_coord(ci, c)).filter(|&ri| runtime.cubes[ci].rules[ri].stet_ref.is_none()) {
                clash_count += 1;
                if clashes.len() < 10 {
                    clashes.push(format!("{}: {} (rule '{}')", runtime.cubes[ci].name, runtime.names(ci, c), runtime.cubes[ci].rules[ri].name));
                }
            }
        }
    }
    if clash_count > 0 {
        return Err(json!({"error": "StructureError",
            "problem": format!("The new rules would calculate {clash_count} cell{} that hold committed inputs.", if clash_count == 1 { "" } else { "s" }),
            "valid_options": clashes,
            "suggestion": "Clear those cells (write_cells with an empty value) and commit, then compile again; or give the rule a target that leaves those inputs alone."}));
    }

    // Attribute values for new elements and new attributes, checked against the committed aliases.
    let mut warnings: Vec<String> = Vec::new();
    let mut attr_plans = Vec::new();
    for (ci, values) in &model.attr_data {
        let ci = *ci;
        if ci >= old_cubes {
            continue;
        }
        let cube = &model.cubes[ci];
        let (d0, d1) = (cube.dims[0], cube.dims[1]);
        let dim = &model.dims[d0];
        let (n0, n1) = (old_count(d0), old_count(d1));
        let added: Vec<&(Vec<u32>, AttrVal)> = values.iter().filter(|(k, _)| k[0] as usize >= n0 || k[1] as usize >= n1).collect();
        if values.len() > added.len() {
            warnings.push(format!("Attribute values in the document for existing elements of '{}' were not applied again: the engine keeps its committed values. Change them with write_cells on cube '{}'.", dim.name, cube.name));
        }
        if model_dir.join("data").join(format!("{}.attributes.csv", dim.name)).exists() {
            warnings.push(format!("data/{}.attributes.csv was not loaded: the engine directory's committed attribute values are kept. Change them with write_cells on cube '{}'.", dim.name, cube.name));
        }
        if added.is_empty() {
            continue;
        }
        let mut texts = crate::load::stored_text(out, &runtime, ci, &keep_all(ci), &text_changes[ci]).map_err(data_err)?;
        let packer = crate::key::Packer::new(&[runtime.dims[d0].n(), runtime.dims[d1].n()]);
        let (mut nums, mut new_texts) = (Vec::new(), Vec::new());
        for (k, v) in &added {
            match v {
                AttrVal::Num(q) => {
                    let nt = dim.attributes[k[1] as usize].2;
                    nums.push((u128::pack(&packer, k), (*q * 10i128.pow(nt.scale.max(2) - nt.scale)) as i64));
                }
                AttrVal::Text(t) => {
                    texts.insert(k.clone(), t.clone());
                    new_texts.push((k.clone(), Some(t.clone())));
                }
            }
        }
        let all: Vec<(Vec<u32>, String)> = texts.into_iter().collect();
        let kinds: Vec<(String, String)> = dim.attr_kinds();
        if let Some((problem, suggestion)) = alias_problem(&dim.name, &kinds, &|k| dim.by_name.get(k).copied(), &|e| dim.elements[e as usize].name.clone(), &all) {
            return Err(json!({"error": "ModelError", "problem": problem, "valid_options": [], "suggestion": suggestion}));
        }
        attr_plans.push((ci, packer, nums, new_texts, added.len()));
    }
    for cube in model.cubes.iter().take(old_cubes) {
        if cube.kind == "model" {
            if let Some(f) = data_file(model_dir, &cube.name) {
                warnings.push(format!("data/{} was not loaded: the engine directory's committed data for cube '{}' is kept. Load changes with niisa load or write_cells.",
                                      f.file_name().unwrap().to_string_lossy(), cube.name));
            }
        }
    }

    // Write: the model files, then the state's model stamp, then new data.
    for (name, v) in [("source.json", doc), ("model.json", &model_json), ("api.json", &api_json)] {
        crate::integrity::write_json(&out.join(name), serde_json::to_vec(v).unwrap()).map_err(data_err)?;
    }
    crate::persist::rehash_state(out).map_err(data_err)?;
    // The new document stands for every structure operation committed so far (8a.3): a restart
    // replays only later ones onto it.
    let through = recovered.records.iter().filter_map(|r| r["v"].as_u64()).fold(recovered.doc.version, u64::max);
    crate::persist::set_structure_from(out, through).map_err(data_err)?;
    crate::log::event(crate::log::Level::Info, "commits_kept", json!({"dir": out.display().to_string(), "version": commits}));
    let mut data = Vec::new();
    let mut new_cubes = Vec::new();
    for cube in model.cubes.iter().skip(old_cubes) {
        new_cubes.push(cube.name.clone());
        if cube.kind != "model" {
            continue;
        }
        if let Some(source) = data_file(model_dir, &cube.name) {
            data.push(crate::load::load(out, &cube.name, &source, true, false, false, Some('.')).map_err(data_err)?);
        } else {
            let _ = std::fs::remove_file(out.join(format!("{}.bin", cube.name)));
            let _ = std::fs::remove_file(out.join(format!("{}.text", cube.name)));
            crate::segments::remove_all(&out, &cube.name);
        }
    }
    for (ci, values) in &model.attr_data {
        if *ci >= old_cubes {
            data.push(write_attributes(&model, *ci, values, model_dir, out).map_err(data_err)?);
        }
    }
    for (ci, packer, nums, texts, n) in attr_plans {
        if !nums.is_empty() {
            crate::load::merge_into_bin(out, &runtime, ci, &packer, nums).map_err(data_err)?;
        }
        if !texts.is_empty() {
            crate::persist::merge_into_text(out, &runtime, ci, &texts).map_err(data_err)?;
        }
        data.push(json!({"cube": model.cubes[ci].name, "attribute_cells_added": n}));
    }
    crate::manifest::update(out, &Default::default()).map_err(data_err)?;
    if model.format == 0 {
        warnings.insert(0, FORMAT_0_WARNING.to_string());
    }
    let mut report = json!({"model": model.name, "out": out.display().to_string(), "compile_seconds": compile_secs, "data": data,
                            "commits_kept": commits, "new_cubes": new_cubes, "seconds": start.elapsed().as_secs_f64()});
    if !warnings.is_empty() {
        report["warnings"] = json!(warnings);
    }
    Ok(report)
}

// ----- 8b.1: rule texts after a rename (renames.py _RuleRewrite) ---------------------------------

/// A rule's text after a rename: the names it renames change where the parser resolves them
/// (against `model`, the model before the rename); everything else stays as written.
pub fn rename_rule(model: &Model, text: &str, cube_name: &str, op: &Value) -> String {
    let cube = model.cubes.iter().position(|c| normalise(&c.name) == normalise(cube_name));
    let mut rw = RuleRewrite { s: text.chars().collect(), cube, model, op, r: crate::renames::Renames::of(std::slice::from_ref(op)), edits: Vec::new(), pin: None, unpin: None, others: Vec::new(), pin_others: false, open: Vec::new() };
    let n = rw.s.len();
    rw.scan(0, n);
    rw.result()
}

/// restructure_cube add (Dec 6; renames.py pin_rule): a rule's text with its references to cube
/// `target` pinned at `dimension`:`element`, ", Dim:Element" before the closing bracket. A
/// reference must name the dimensions its cube does not share, and one that shares it would
/// follow the cell and read another value; pinned, it reads what it read before.
pub fn pin_rule(model: &Model, text: &str, cube_name: &str, target: &str, dimension: &str, element: &str) -> String {
    let cube = model.cubes.iter().position(|c| normalise(&c.name) == normalise(cube_name));
    let tgt = model.cubes.iter().position(|c| normalise(&c.name) == normalise(target));
    let (Some(cube), Some(tgt)) = (cube, tgt) else { return text.to_string() };
    if cube == tgt {
        return text.to_string();
    }
    let op = json!({"op": "pin", "kind": "pin"});
    let mut rw = RuleRewrite { s: text.chars().collect(), cube: Some(cube), model, op: &op, r: crate::renames::Renames::of(&[]), edits: Vec::new(),
                               pin: Some((tgt, format!(", {dimension}:{element}"))), unpin: None, others: Vec::new(),
                               pin_others: false, open: Vec::new() };
    let n = rw.s.len();
    rw.scan(0, n);
    rw.result()
}

/// restructure_cube remove (Dec 7; renames.py unpin_rule): a rule's text with the items naming
/// `dimension`:`keep` taken out of its references to cube `target` (and its companion), and the
/// other elements of `dimension` such references name. In `target`'s own rules, references to
/// other cubes that follow `dimension` get it pinned at `keep`.
pub fn unpin_rule(model: &Model, text: &str, cube_name: &str, target: &str, dimension: &str, keep: &str) -> (String, Vec<String>) {
    let cube = model.cubes.iter().position(|c| normalise(&c.name) == normalise(cube_name));
    let tgt = model.cubes.iter().position(|c| normalise(&c.name) == normalise(target));
    let dim = model.dims.iter().position(|d| normalise(&d.name) == normalise(dimension));
    let (Some(cube), Some(tgt), Some(dim)) = (cube, tgt, dim) else { return (text.to_string(), vec![]) };
    let mut targets = vec![tgt];
    targets.extend(model.cubes.iter().enumerate().filter(|(_, c)| c.kind == "input" && c.of == Some(tgt)).map(|(i, _)| i));
    let op = json!({"op": "unpin", "kind": "unpin"});
    let mut rw = RuleRewrite { s: text.chars().collect(), cube: Some(cube), model, op: &op, r: crate::renames::Renames::of(&[]), edits: Vec::new(),
                               pin: None, pin_others: targets.contains(&cube), unpin: Some((targets, dim, keep.to_string())), others: Vec::new(),
                               open: Vec::new() };
    let n = rw.s.len();
    rw.scan(0, n);
    (rw.result(), rw.others)
}

/// restructure_cube remove (Dec 7; api.py _restructure_remove): for taking `dimension` out of
/// cube `cube` keeping its leaf `keep`, against the sandbox's document: the rule texts that
/// change (cube -> rule index -> text) and the rules and subsets that refuse the step.
pub fn remove_check(doc: &Value, cube: &str, dimension: &str, keep: &str) -> Res<(Value, Vec<String>)> {
    let model = parse_model(doc)?;
    let Some(t) = model.cubes.iter().position(|c| normalise(&c.name) == normalise(cube) && c.kind == "model") else { return Ok((json!({}), vec![])) };
    let Some(p) = model.cubes[t].dims.iter().position(|&d| normalise(&model.dims[d].name) == normalise(dimension)) else { return Ok((json!({}), vec![])) };
    let d = model.cubes[t].dims[p];
    let Some(&k) = model.dims[d].by_name.get(&normalise(keep)) else { return Ok((json!({}), vec![])) };
    let dname = model.dims[d].name.clone();
    let kname = model.dims[d].elements[k as usize].name.clone();
    let mut targets = vec![t];
    targets.extend(model.cubes.iter().enumerate().filter(|(_, c)| c.kind == "input" && c.of == Some(t)).map(|(i, _)| i));
    let mut problems = Vec::new();
    let mut rules = Map::new();
    for (ci, c) in model.cubes.iter().enumerate() {
        if c.deleted || c.rules_text.is_empty() {
            continue;
        }
        for (i, (text, rule)) in c.rules_text.iter().zip(&c.rules).enumerate() {
            let mut why = remove_problem(&model, ci, rule, &targets, p, k, &dname);
            if why.is_none() {
                let (new, others) = unpin_rule(&model, text, &c.name, &model.cubes[t].name, &dname, &kname);
                if !others.is_empty() {
                    why = Some(format!("names {} of '{dname}'", others.iter().map(|o| py_str_pub(&json!(o))).collect::<Vec<_>>().join(", ")));
                } else if new != *text {
                    let e = rules.entry(c.name.clone()).or_insert_with(|| json!({}));
                    e[i.to_string()] = json!(new);
                }
            }
            if let Some(why) = why {
                problems.push(format!("{}: rule '{}' {why}", c.name, rule.name));
            }
        }
    }
    let tname = model.cubes[t].name.clone();
    for dim in doc["dimensions"].as_array().into_iter().flatten() {
        let Some(subsets) = dim.get("subsets").and_then(|s| s.as_object()) else { continue };
        let own = normalise(dim["name"].as_str().unwrap_or_default()) == normalise(&dname);
        for (sname, spec) in subsets {
            let why = if own && subset_problem(spec, &tname, &model.dims[d], "\u{0}").is_some() {
                Some(format!("reads each element's value from cells of '{tname}' along '{dname}'"))
            } else {
                subset_problem(spec, &tname, &model.dims[d], &kname)
            };
            if let Some(why) = why {
                problems.push(format!("subset '{sname}' of '{}' {why}", dim["name"].as_str().unwrap_or_default()));
            }
        }
    }
    Ok((Value::Object(rules), problems))
}

/// api.py _subset_problem.
fn subset_problem(spec: &Value, cube: &str, dim: &Dim, keep: &str) -> Option<String> {
    match spec {
        Value::Object(m) => {
            if m.get("cube").and_then(|c| c.as_str()).is_some_and(|c| normalise(c) == normalise(cube)) {
                let empty = Map::new();
                let cell = m.get("cell").and_then(|c| c.as_object()).unwrap_or(&empty);
                if cell.iter().any(|(k, v)| normalise(k) == normalise(&dim.name) && !v.is_null()) {
                    return Some(format!("names '{}' in the cell it filters on (leave it out: once removed, the cube holds '{keep}' alone)", dim.name));
                }
                if let Some(read) = default_name(dim).filter(|r| normalise(r) != normalise(keep)) {
                    return Some(format!("filters on cells of '{cube}' at '{read}' of '{}', which hold more than '{keep}'", dim.name));
                }
            }
            m.values().find_map(|v| subset_problem(v, cube, dim, keep))
        }
        Value::Array(a) => a.iter().find_map(|v| subset_problem(v, cube, dim, keep)),
        _ => None,
    }
}

/// api.py _remove_problem: why a rule of cube `ci` stops having a meaning once the dimension at
/// position `p` leaves targets[0], keeping element `keep`; None: it keeps it.
fn remove_problem(model: &Model, ci: usize, rule: &Rule, targets: &[usize], p: usize, keep: u32, dname: &str) -> Option<String> {
    let own = ci == targets[0];
    if own && rule.target.iter().any(|(pos, cells)| *pos == p && !(cells.get(keep as usize) == Some(&true) && cells.iter().filter(|b| **b).count() == 1)) {
        return Some(format!("calculates elements of '{dname}' other than the kept one"));
    }
    let tname = &model.cubes[targets[0]].name;
    let ref_problem = |i: usize| -> Option<String> {
        let r = &rule.refs[i];
        if own && r.attr_of.as_ref().is_some_and(|(d, _)| normalise(d) == normalise(dname)) {
            return Some(format!("reads attributes of '{dname}' for each cell"));
        }
        if !targets.contains(&r.cube) {
            return None;
        }
        if r.lookups.iter().any(|(pos, _)| *pos == p) {
            return Some(format!("looks up an element of '{dname}'"));
        }
        if r.overrides.iter().any(|&(pos, e)| pos == p && e != keep) {
            return Some(format!("reads elements of '{dname}' other than the kept one"));
        }
        if !own && r.shared.iter().any(|&(pos, _)| pos == p) {
            return Some(format!("reads '{tname}' at the cell's own element of '{dname}'"));
        }
        None
    };
    fn walk(n: &Node, rule: &Rule, own: bool, p: usize, dname: &str, rp: &dyn Fn(usize) -> Option<String>) -> Option<String> {
        let with_ref = |i: usize| -> Option<String> {
            rp(i).or_else(|| rule.refs[i].lookup_nodes.iter().chain(rule.refs[i].lookups.iter().map(|(_, x)| x))
                .find_map(|x| walk(x, rule, own, p, dname, rp)))
        };
        match n {
            Node::Element { pos, .. } if own && *pos == p => Some(format!("uses the cell's element of '{dname}'")),
            Node::Parent { pos, .. } if own && *pos == p => Some(format!("looks along '{dname}'")),
            Node::Lookup(inner, pos) => if own && *pos == p { Some(format!("looks along '{dname}'")) } else { walk(inner, rule, own, p, dname, rp) },
            Node::Leaves { r, pos, .. } => if own && *pos == Some(p) { Some(format!("reads the last leaf along '{dname}'")) } else { with_ref(*r) },
            Node::Ref(i) => with_ref(*i),
            Node::TextIs { r, .. } | Node::Date { r, .. } => with_ref(*r),
            Node::Bin(_, a, b) => walk(a, rule, own, p, dname, rp).or_else(|| walk(b, rule, own, p, dname, rp)),
            Node::Neg(x) | Node::DateCall(x) => walk(x, rule, own, p, dname, rp),
            Node::Call(_, args) => args.iter().find_map(|x| walk(x, rule, own, p, dname, rp)),
            _ => None,
        }
    }
    walk(&rule.expr, rule, own, p, dname, &ref_problem)
}

struct RuleRewrite<'a> {
    s: Vec<char>,
    cube: Option<usize>,
    model: &'a Model,
    op: &'a Value,
    r: crate::renames::Renames,
    edits: Vec<(usize, usize, String)>,
    /// pin_rule: the cube whose references get the qualifier, and the qualifier.
    pin: Option<(usize, String)>,
    /// unpin_rule (Dec 7): the cubes whose references lose the items naming the removed
    /// dimension's kept leaf (the cube and its companion), the dimension, and the leaf; the
    /// other elements of it such references name go to `others`.
    unpin: Option<(Vec<usize>, usize, String)>,
    others: Vec<String>,
    /// unpin_rule (Dec 8; renames.py _UnpinRewrite): in the cube's own rules, references to other
    /// cubes that have the dimension and do not name it get "Dim:keep" pinned. Open references:
    /// their cube and whether they name the dimension.
    pin_others: bool,
    open: Vec<(Option<usize>, bool)>,
}

impl RuleRewrite<'_> {
    fn text(&self, a: usize, b: usize) -> String {
        self.s[a..b].iter().collect()
    }

    fn edit(&mut self, a: usize, b: usize, new: String) {
        if normalise(&self.text(a, b)) != normalise(&new) {
            self.edits.push((a, b, new));
        }
    }

    fn result(&self) -> String {
        let mut out = self.s.clone();
        let mut edits = self.edits.clone();
        edits.sort_by(|x, y| y.cmp(x));
        for (a, b, new) in edits {
            out.splice(a..b, new.chars());
        }
        out.into_iter().collect()
    }

    /// renames.py _UnpinRewrite.item.
    fn unpin_item(&mut self, a: usize, hit: (Option<(usize, usize)>, (usize, usize), Item), c: usize) {
        let (dspan, (nlo, nhi), (dim_text, name, is_subset)) = hit;
        let Some((targets, dim, keep)) = self.unpin.clone() else { return };
        if !targets.contains(&c) || is_subset || name.starts_with('\u{0}') {
            return;
        }
        let d = self.model.cubes[c].dims.iter().copied()
            .filter(|&d| dim_text.as_ref().map_or(true, |t| normalise(t) == normalise(&self.model.dims[d].name)))
            .find(|&d| self.model.dims[d].has(&name));
        if d != Some(dim) {
            return;
        }
        if normalise(&name) != normalise(&keep) {
            self.others.push(name);
            return;
        }
        let (start, end) = self.trimmed(a + dspan.map_or(nlo, |(lo, _)| lo), a + nhi);
        let s = &self.s;
        let mut j = end;
        while j < s.len() && s[j] == ' ' {
            j += 1;
        }
        if j < s.len() && s[j] == ',' {
            j += 1;
            while j < s.len() && s[j] == ' ' {
                j += 1;
            }
            self.edits.push((start, j, String::new()));
            return;
        }
        let mut i = start;
        while i > 0 && s[i - 1] == ' ' {
            i -= 1;
        }
        if i > 0 && s[i - 1] == ',' {
            self.edits.push((i - 1, end, String::new()));
            return;
        }
        self.edits.push((start, end, String::new()));
    }

    fn cube_named(&self, name: &str) -> Option<usize> {
        self.model.cubes.iter().position(|c| normalise(&c.name) == normalise(name))
    }

    fn kind(&self) -> String {
        self.op["kind"].as_str().unwrap_or_default().to_string()
    }

    fn word_start(c: char) -> bool {
        c.is_ascii_alphabetic() || c == '_'
    }

    /// The words of a cube reference starting at i (renames.py: _CUBE_REF), if '!' (not !=)
    /// follows them: (end of the words, the words).
    fn cube_ref(&self, i: usize, b: usize) -> Option<(usize, Vec<String>)> {
        let s = &self.s;
        let mut j = i;
        if s[j] == '#' {
            j += 1;
        }
        if j >= b || !Self::word_start(s[j]) {
            return None;
        }
        let mut words = Vec::new();
        let mut start = i;
        let mut end;
        loop {
            let mut e = j;
            while e < b && is_word(s[e]) {
                e += 1;
            }
            words.push(s[start..e].iter().collect::<String>());
            end = e;
            let mut k = e;
            while k < b && s[k].is_whitespace() {
                k += 1;
            }
            if k > e && k < b && Self::word_start(s[k]) {
                start = k;
                j = k;
                continue;
            }
            break;
        }
        let mut k = end;
        while k < b && s[k].is_whitespace() {
            k += 1;
        }
        if k < b && s[k] == '!' && s.get(k + 1) != Some(&'=') { Some((end, words)) } else { None }
    }

    fn scan(&mut self, a: usize, b: usize) {
        let mut i = a;
        while i < b {
            let ch = self.s[i];
            if ch == '"' {
                i = match self.s[i + 1..].iter().position(|&c| c == '"') { Some(p) => i + 1 + p + 1, None => b };
                continue;
            }
            if ch == '[' {
                let fmt = self.model.format;
                let Some(end) = close_bracket(&self.s, i, fmt) else { return };
                self.reference(i + 1, end, self.cube);
                i = end + 1;
                continue;
            }
            let starts = ch.is_alphabetic() || ch == '_' || ch == '#';
            if starts && (i == a || !(self.s[i - 1].is_alphanumeric() || self.s[i - 1] == '_')) {
                if let Some((wend, words)) = self.cube_ref(i, b) {
                    if words.len() > 1 && KEYWORDS.contains(&words[0].to_lowercase().as_str()) {
                        i += words[0].chars().count();
                        continue;
                    }
                    let Some(start) = self.s[wend..].iter().position(|&c| c == '[').map(|p| p + wend) else { return };
                    let fmt = self.model.format;
                    let Some(end) = close_bracket(&self.s, start, fmt) else { return };
                    let name = words.join(" ");
                    let new = self.r.cube(&name, false);
                    self.edit(i, wend, new);
                    let target = self.cube_named(&name);
                    self.reference(start + 1, end, target);
                    i = end + 1;
                    continue;
                }
                if !Self::word_start(ch) {
                    i += 1;
                    continue;
                }
                let mut e = i;
                while e < b && is_word(self.s[e]) {
                    e += 1;
                }
                let ident: String = self.s[i..e].iter().collect::<String>().to_lowercase();
                let mut j = e;
                while j < b && self.s[j].is_whitespace() {
                    j += 1;
                }
                if ["attr", "parent", "prev", "next"].contains(&ident.as_str()) && j < b && self.s[j] == '(' {
                    i = self.call(&ident, j + 1, b);
                    continue;
                }
                i = e;
                continue;
            }
            i += 1;
        }
    }

    /// attr(Dim, "Attribute"), parent(Dim), prev(Dim[, n]), next(Dim[, n]).
    fn call(&mut self, func: &str, mut i: usize, b: usize) -> usize {
        while i < b && self.s[i].is_whitespace() {
            i += 1;
        }
        let first = i;
        let mut last = i;
        loop {
            if !(i < b && Self::word_start(self.s[i])) {
                break;
            }
            while i < b && is_word(self.s[i]) {
                i += 1;
            }
            last = i;
            while i < b && self.s[i] == ' ' {
                i += 1;
            }
            if i >= b || !(self.s[i].is_alphabetic() || self.s[i] == '_') {
                break;
            }
        }
        if last == first {
            return i;
        }
        let dim = self.text(first, last);
        let new = self.r.dimension(&dim, false);
        self.edit(first, last, new);
        if func == "attr" {
            let q = self.s[last..].iter().position(|&c| c == '"').map(|p| p + last);
            if let Some(q) = q {
                if let Some(close) = self.s[q + 1..].iter().position(|&c| c == '"').map(|p| p + q + 1) {
                    if self.text(last, q).trim() == "," {
                        let op = self.op;
                        if self.kind() == "attribute" && normalise(op["dimension"].as_str().unwrap_or_default()) == normalise(&dim)
                            && normalise(&self.text(q + 1, close)) == normalise(op["from"].as_str().unwrap_or_default()) {
                            self.edits.push((q + 1, close, op["to"].as_str().unwrap_or_default().to_string()));
                        }
                        return close + 1;
                    }
                }
            }
        }
        last
    }

    /// unpin_rule: whether a reference to `cube` in the cube's own rule gets the dimension pinned.
    fn pins(&self, cube: Option<usize>) -> bool {
        let (Some(c), Some((targets, dim, _))) = (cube, &self.unpin) else { return false };
        self.pin_others && !targets.contains(&c) && self.model.cubes[c].dims.contains(dim)
    }

    fn reference(&mut self, a: usize, b: usize, cube: Option<usize>) {
        self.open.push((cube, false));
        self.reference_items(a, b, cube);
        let (_, named) = self.open.pop().unwrap();
        if self.pins(cube) && !named {
            let (_, dim, keep) = self.unpin.clone().unwrap();
            let sep = if self.text(a, b).trim().is_empty() { "" } else { ", " };
            self.edits.push((b, b, format!("{sep}{}:{keep}", self.model.dims[dim].name)));
        }
    }

    fn reference_items(&mut self, a: usize, b: usize, cube: Option<usize>) {
        if let Some((tgt, q)) = &self.pin {
            if cube == Some(*tgt) && cube != self.cube {
                self.edits.push((b, b, q.clone()));
            }
        }
        let mut masked: Vec<char> = self.s[a..b].to_vec();
        let mut i = a;
        while i < b {
            if self.s[i] == ':' && lookup_starts(&self.s, i + 1) {
                if let Some(end) = lookup_end(&self.s, i + 1).filter(|&e| e <= b) {
                    self.scan(i + 1, end);
                    for k in i + 1..end {
                        masked[k - a] = '\u{0}';
                    }
                    i = end;
                    continue;
                }
            }
            i += 1;
        }
        let Some(c) = cube else { return };
        let subsets: Vec<String> = self.model.cubes[c].dims.iter().flat_map(|&d| self.model.subsets[d].iter().map(|x| normalise(&py_str(&x["name"])))).collect();
        let mut lists = Vec::new();
        let mut k = 0;
        while k < masked.len() {
            if masked[k] == '{' {
                if let Some(end) = masked[k..].iter().position(|&x| x == '}').map(|p| p + k) {
                    let inner: String = masked[k + 1..end].iter().collect();
                    if end > k && inner.contains(',') && !subsets.contains(&normalise(&inner)) {
                        lists.push((a + k + 1, a + end));
                        for x in masked.iter_mut().take(end + 1).skip(k) {
                            *x = '\u{1}';
                        }
                        k = end + 1;
                        continue;
                    }
                }
            }
            k += 1;
        }
        self.items(a, &masked, c, &lists);
    }

    fn items(&mut self, a: usize, text: &[char], c: usize, lists: &[(usize, usize)]) {
        let dims: Vec<String> = self.model.cubes[c].dims.iter().map(|&d| normalise(&self.model.dims[d].name)).collect();
        let mut bounds = Vec::new();
        let mut start = 0;
        for k in 0..=text.len() {
            if k == text.len() || text[k] == ',' {
                bounds.push((start, k));
                start = k + 1;
            }
        }
        let mut n = 0;
        while n < bounds.len() {
            let mut matched = false;
            for m in (n + 1..=bounds.len()).rev() {
                let (lo, hi) = (bounds[n].0, bounds[m - 1].1);
                if let Some(hit) = self.reading(text, lo, hi, &dims, c) {
                    self.item(a, hit, c);
                    n = m;
                    matched = true;
                    break;
                }
            }
            if matched {
                continue;
            }
            let (lo, hi) = bounds[n];
            if let Some(colon) = text[lo..hi].iter().position(|&x| x == ':').map(|p| p + lo) {
                self.qualifier(a, text, lo, colon);
                if text[colon..hi].contains(&'\u{1}') {
                    let q: String = text[lo..colon].iter().collect();
                    if let Some(d) = self.model.cubes[c].dims.iter().copied().find(|&d| normalise(&self.model.dims[d].name) == normalise(q.trim())) {
                        for &(la, lb) in lists {
                            if a + colon < la && la < a + hi {
                                self.list_names(la, lb, d);
                            }
                        }
                    }
                }
            }
            n += 1;
        }
    }

    /// The first reading of text[lo..hi] that names something: (dim span, name span, item).
    #[allow(clippy::type_complexity)]
    fn reading(&self, text: &[char], lo: usize, hi: usize, dims: &[String], c: usize) -> Option<(Option<(usize, usize)>, (usize, usize), Item)> {
        let seg: String = text[lo..hi].iter().collect();
        let segc: Vec<char> = seg.chars().collect();
        for (ci, &ch) in segc.iter().enumerate() {
            let left: String = segc[..ci].iter().collect();
            if ch == ':' && dims.contains(&normalise(&left)) {
                let right: String = segc[ci + 1..].iter().collect();
                let item = subset_item(Some(left.trim().to_string()), right.trim());
                if names_something(self.model, c, &item) {
                    return Some((Some((lo, lo + ci)), (lo + ci + 1, hi), item));
                }
            }
        }
        let item = subset_item(None, seg.trim());
        if names_something(self.model, c, &item) { Some((None, (lo, hi), item)) } else { None }
    }

    fn trimmed(&self, x: usize, y: usize) -> (usize, usize) {
        let raw = self.text(x, y);
        let lead = raw.chars().count() - raw.trim_start().chars().count();
        let trail = raw.chars().count() - raw.trim_end().chars().count();
        (x + lead, y - trail)
    }

    fn qualifier(&mut self, a: usize, _text: &[char], lo: usize, colon: usize) {
        let (x, y) = self.trimmed(a + lo, a + colon);
        if let (Some((_, dim, _)), Some(top)) = (&self.unpin, self.open.last()) {
            if normalise(&self.text(x, y)) == normalise(&self.model.dims[*dim].name) && !top.1 {
                self.open.last_mut().unwrap().1 = true;
            }
        }
        let new = self.r.dimension(&self.text(x, y), false);
        self.edit(x, y, new);
    }

    fn element_name(&mut self, x: usize, y: usize, d: usize) {
        let (kind, op) = (self.kind(), self.op);
        let dn = &self.model.dims[d].name;
        let written = self.text(x, y);
        let from = op["from"].as_str().unwrap_or_default();
        let od = op["dimension"].as_str().unwrap_or_default();
        let hit = (kind == "element" && normalise(dn) == normalise(od)) || (kind == "attribute" && normalise(dn) == normalise(&format!("#_{od}_")));
        if hit && normalise(&written) == normalise(from) {
            self.edits.push((x, y, op["to"].as_str().unwrap_or_default().to_string()));
        }
    }

    fn list_names(&mut self, la: usize, lb: usize, d: usize) {
        let mut pos = la;
        let inner = self.text(la, lb);
        for piece in inner.split(',') {
            let len = piece.chars().count();
            let (x, y) = self.trimmed(pos, pos + len);
            self.element_name(x, y, d);
            pos += len + 1;
        }
    }

    fn item(&mut self, a: usize, hit: (Option<(usize, usize)>, (usize, usize), Item), c: usize) {
        if self.unpin.is_some() {
            if !self.open.is_empty() && self.pins(Some(c)) {
                let dim = self.unpin.as_ref().unwrap().1;
                let (_, _, (dim_text, name, is_subset)) = &hit;
                let named = match dim_text {
                    Some(t) => normalise(t) == normalise(&self.model.dims[dim].name),
                    None if name.starts_with('\u{0}') => false,
                    None => self.model.cubes[c].dims.iter().copied().find(|&d| if *is_subset {
                        self.model.subsets[d].iter().any(|x| normalise(&py_str(&x["name"])) == normalise(name))
                    } else {
                        self.model.dims[d].has(name)
                    }) == Some(dim),
                };
                if named {
                    self.open.last_mut().unwrap().1 = true;
                }
                return;
            }
            return self.unpin_item(a, hit, c);
        }
        let (dspan, (nlo, nhi), (dim_text, name, is_subset)) = hit;
        if let Some((dlo, dhi)) = dspan {
            let (x, y) = self.trimmed(a + dlo, a + dhi);
            let new = self.r.dimension(&self.text(x, y), false);
            self.edit(x, y, new);
        }
        if is_subset || name.starts_with('\u{0}') {
            return;
        }
        let d = self.model.cubes[c].dims.iter().copied()
            .filter(|&d| dim_text.as_ref().map_or(true, |t| normalise(t) == normalise(&self.model.dims[d].name)))
            .find(|&d| self.model.dims[d].has(&name));
        let Some(d) = d else { return };
        let (x, y) = self.trimmed(a + nlo, a + nhi);
        self.element_name(x, y, d);
    }
}

#[cfg(test)]
mod parse_timing {
    /// Dec 25: the time a compile of a 1M-element dimension takes (the wide audit's shape: 1,000
    /// groups under All, items spread over them in load order, the ledger in load order).
    /// `cargo test --release parse_1m -- --ignored --nocapture`
    #[test]
    #[ignore]
    fn parse_1m() {
        use serde_json::json;
        let (n, groups) = (1_000_000usize, 1000usize);
        let mut main = vec![json!("All")];
        main.extend((0..groups).map(|g| json!(format!("  G{g:04}"))));
        let brands = 500usize;
        let mut cons = serde_json::Map::new();
        for g in 0..groups {
            cons.insert(format!("G{g:04}"), json!((0..n / groups).map(|k| json!([format!("I{:07}", k * groups + g), 1])).collect::<Vec<_>>()));
        }
        for b in 0..brands {
            cons.insert(format!("B{b:03}"), json!((0..n / brands).map(|k| json!([format!("I{:07}", k * brands + b), 1])).collect::<Vec<_>>()));
        }
        let mut by_brand = vec![json!("All Brands")];
        by_brand.extend((0..brands).map(|b| json!(format!("  B{b:03}"))));
        let doc = json!({"format": 1, "name": "Wide", "dimensions": [
            {"name": "Item", "hierarchies": {"Main": main, "Brands": by_brand}, "consolidations": cons,
             "attributes": {"Colour": {"kind": "text"}, "Size": {"kind": "text"}}},
            {"name": "Measure", "elements": {"Units": {}, "Price": {}}}],
            "cubes": [{"name": "Sales", "dimensions": ["Item", "Measure"]}]});
        let mut names: Vec<String> = vec!["All".into()];
        names.extend((0..groups).map(|g| format!("G{g:04}")));
        names.push("All Brands".into());
        names.extend((0..brands).map(|b| format!("B{b:03}")));
        names.extend((0..n).map(|i| format!("I{i:07}")));
        let ledger = json!({"dimensions": [{"name": "Item", "elements": names}, {"name": "Measure", "elements": ["Units", "Price"]}], "cubes": ["Sales"]});
        let times: usize = std::env::var("PARSE_TIMES").ok().and_then(|t| t.parse().ok()).unwrap_or(3);
        for _ in 0..times {
            let t = std::time::Instant::now();
            let m = super::parse_model_with(&doc, Some(&ledger)).unwrap();
            eprintln!("parse 1M: {:.3} s ({} elements)", t.elapsed().as_secs_f64(), m.dims[0].elements.len());
            let t = std::time::Instant::now();
            let c: Vec<super::Dim> = m.dims.iter().map(|d| d.copy()).collect();
            eprintln!("copy dims: {:.3} s", t.elapsed().as_secs_f64());
            let t = std::time::Instant::now();
            let e: Vec<Vec<super::Elem>> = m.dims.iter().map(|d| d.elements.clone()).collect();
            eprintln!("  of which elements: {:.3} s", t.elapsed().as_secs_f64());
            let t = std::time::Instant::now();
            let b: Vec<_> = m.dims.iter().map(|d| d.by_name.clone()).collect();
            eprintln!("  of which by_name: {:.3} s", t.elapsed().as_secs_f64());
            let t = std::time::Instant::now();
            assert!(doc == doc.clone());
            eprintln!("doc clone + compare: {:.3} s", t.elapsed().as_secs_f64());
            drop((c, e, b));
        }
    }
}
