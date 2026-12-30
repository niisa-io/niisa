// SPDX-License-Identifier: AGPL-3.0-only
//! Subsets (milestone 7c), following niisa_ref/subsets.py: the regular-expression syntax both
//! engines share (checked with the reference's messages word for word, then compiled with the
//! regex crate), and the evaluation of a subset's stages in the server.
//!
//! The compiler checks definitions and resolves their names (compile.rs define_subsets); api.json
//! carries each dimension's subsets in that resolved form (subsets.py subset_json), which the
//! server reads into `SubsetDef`.

use crate::api::{Api, V};
use crate::dec::Dec;
use crate::key::Key;
use crate::meta::DimMeta;
use serde::Deserialize;
use serde_json::Value;
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

pub const MAX_PATTERN: usize = 1000; // characters in one regular expression
pub const MAX_PATTERNS: usize = 20; // alternatives in one text stage
pub const MAX_REPEAT: u64 = 1000; // the largest count in {n} or {n,m}

const META: &str = "\\.+*?()|[]{}^$#&-~"; // the characters that may be escaped (Rust's meta characters)
const CLASS_ESCAPES: &str = "dDwWsS";
const ESCAPES_TEXT: &str = r"\d \D \w \W \s \S \b \B \A \z \n \t \r \f \v \a \xHH \uHHHH \UHHHHHHHH";

fn char_escape(c: char) -> Option<char> {
    Some(match c {
        'n' => '\n',
        't' => '\t',
        'r' => '\r',
        'f' => '\x0c',
        'v' => '\x0b',
        'a' => '\x07',
        _ => return None,
    })
}

fn hex_len(c: char) -> Option<usize> {
    match c {
        'x' => Some(2),
        'u' => Some(4),
        'U' => Some(8),
        _ => None,
    }
}

/// A refused pattern: (problem, suggestion), raised as a ModelError with no options.
pub type Refusal = (String, String);

struct Checker<'a> {
    pattern: &'a str,
    chars: Vec<char>,
    where_: &'a str,
}

impl Checker<'_> {
    fn refuse(&self, feature: &str, suggestion: &str) -> Refusal {
        (format!("The pattern '{}' in {} uses {feature}, which subsets do not support.", self.pattern, self.where_), suggestion.to_string())
    }

    fn slice(&self, a: usize, b: usize) -> String {
        let (a, b) = (a.min(self.chars.len()), b.min(self.chars.len()));
        self.chars[a..b.max(a)].iter().collect()
    }

    fn at(&self, i: usize) -> Option<char> {
        self.chars.get(i).copied()
    }

    /// \xHH, \uHHHH or \UHHHHHHHH with the letter at j: the index after it, and its code point.
    fn hex_escape(&self, j: usize, letter: char) -> Result<(usize, u32), Refusal> {
        let n = hex_len(letter).unwrap();
        if self.at(j + 1) == Some('{') {
            return Err(self.refuse(&format!("the escape \\{letter}{{...}}"), "Write the character as \\xHH, \\uHHHH or \\UHHHHHHHH."));
        }
        let digits = self.slice(j + 1, j + 1 + n);
        if digits.chars().count() != n || !digits.chars().all(|c| c.is_ascii_hexdigit()) {
            return Err(self.refuse(&format!("an incomplete escape \\{letter}"), &format!("Give exactly {n} hex digits after \\{letter}.")));
        }
        let v = u32::from_str_radix(&digits, 16).unwrap();
        if v > 0x10FFFF || (0xD800..=0xDFFF).contains(&v) {
            return Err(self.refuse(&format!("the escape \\{letter}{digits}, which is not a Unicode character"), "Give a Unicode scalar value."));
        }
        Ok((j + 1 + n, v))
    }

    fn escape_problem(&self, c: char) -> Refusal {
        if c.is_ascii_digit() {
            return self.refuse("a backreference or octal escape", "Backreferences are not supported; match the text itself instead.");
        }
        if c == 'p' || c == 'P' {
            return self.refuse("a Unicode class such as \\p{L}", "Use \\w, \\d, \\s or a character class such as [a-z].");
        }
        if c == 'k' {
            return self.refuse("a named backreference", "Backreferences are not supported; match the text itself instead.");
        }
        if c == 'Z' {
            return self.refuse("\\Z", "Use \\z for the end of the text, or $.");
        }
        self.refuse(&format!("the escape \\{c}"),
                    &format!("Escape only these punctuation characters: \\ . + * ? ( ) | [ ] {{ }} ^ $ # & - ~, or use one of {ESCAPES_TEXT}."))
    }

    /// The character class starting at chars[i] == '[': the index after it.
    fn class(&self, mut i: usize) -> Result<usize, Refusal> {
        let n = self.chars.len();
        i += 1;
        if self.at(i) == Some('^') {
            i += 1;
        }
        let mut first = true;
        let mut prev: Option<u32> = None; // the code point of the last single character, for a range
        let range_follows = |k: usize| self.at(k) == Some('-') && !matches!(self.at(k + 1), Some(']') | None);
        loop {
            if i >= n {
                return Err(self.refuse("a character class that is not closed", "Close every [ with a ], or escape a literal [ as \\[."));
            }
            let c = self.chars[i];
            if c == ']' && !first {
                break;
            }
            first = false;
            if c == '[' {
                return Err(self.refuse("a [ inside a character class", "Escape it as \\[; nested classes and classes such as [:alpha:] are not supported."));
            }
            let pair = self.slice(i, i + 2);
            if pair == "&&" || pair == "--" || pair == "~~" {
                return Err(self.refuse(&format!("'{pair}' inside a character class"), &format!("Escape the characters, such as \\{c}\\{c}.")));
            }
            if c == '-' && prev.is_some() && !matches!(self.at(i + 1), Some(']') | None) {
                let lo = prev.unwrap();
                i += 1;
                let c2 = self.chars[i];
                let hi;
                if c2 == '\\' {
                    let Some(e) = self.at(i + 1) else { return Err(self.refuse("a backslash at the end", "Escape a backslash as \\\\.")) };
                    if META.contains(e) {
                        hi = e as u32;
                        i += 2;
                    } else if let Some(x) = char_escape(e) {
                        hi = x as u32;
                        i += 2;
                    } else if hex_len(e).is_some() {
                        let (j, v) = self.hex_escape(i + 1, e)?;
                        hi = v;
                        i = j;
                    } else if CLASS_ESCAPES.contains(e) {
                        return Err(self.refuse(&format!("a range that ends in \\{e}"), "Ranges go between single characters, such as a-z."));
                    } else {
                        return Err(self.escape_problem(e));
                    }
                } else if c2 == '[' {
                    return Err(self.refuse("a [ inside a character class", "Escape it as \\[; nested classes and classes such as [:alpha:] are not supported."));
                } else {
                    hi = c2 as u32;
                    i += 1;
                }
                if hi < lo {
                    let show = |x: u32| crate::write::py_str_repr(&char::from_u32(x).unwrap_or('\u{fffd}').to_string());
                    return Err(self.refuse(&format!("a range from {} down to {}", show(lo), show(hi)), "Give the lower character first, such as a-z."));
                }
                if range_follows(i) {
                    return Err(self.refuse("a - right after a range", "Escape a literal - as \\-, or put it last in the class."));
                }
                prev = None;
                continue;
            }
            if c == '\\' {
                let Some(e) = self.at(i + 1) else { return Err(self.refuse("a backslash at the end", "Escape a backslash as \\\\.")) };
                if META.contains(e) {
                    prev = Some(e as u32);
                    i += 2;
                } else if let Some(x) = char_escape(e) {
                    prev = Some(x as u32);
                    i += 2;
                } else if hex_len(e).is_some() {
                    let (j, v) = self.hex_escape(i + 1, e)?;
                    prev = Some(v);
                    i = j;
                } else if CLASS_ESCAPES.contains(e) {
                    prev = None;
                    i += 2;
                    if range_follows(i) {
                        return Err(self.refuse(&format!("a range that starts at \\{e}"), "Ranges go between single characters, such as a-z."));
                    }
                } else {
                    return Err(self.escape_problem(e));
                }
                continue;
            }
            prev = Some(c as u32);
            i += 1;
        }
        Ok(i + 1)
    }

    fn starts(&self, i: usize, s: &str) -> bool {
        let k = s.chars().count();
        i + k <= self.chars.len() && self.slice(i, i + k) == s
    }

    /// subsets.py regex_to_python, its checks only: the first unsupported feature, if any.
    fn check(&self) -> Result<(), Refusal> {
        let n = self.chars.len();
        let mut depth = 0usize; // open groups
        let mut names: Vec<String> = Vec::new();
        let (mut can_repeat, mut after_repeat, mut lazy) = (false, false, false);
        let mut i = 0;
        while i < n {
            let c = self.chars[i];
            match c {
                '\\' => {
                    let Some(e) = self.at(i + 1) else { return Err(self.refuse("a backslash at the end", "Escape a backslash as \\\\.")) };
                    if META.contains(e) || CLASS_ESCAPES.contains(e) || char_escape(e).is_some() {
                        i += 2;
                        (can_repeat, after_repeat) = (true, false);
                    } else if hex_len(e).is_some() {
                        i = self.hex_escape(i + 1, e)?.0;
                        (can_repeat, after_repeat) = (true, false);
                    } else if "bBAz".contains(e) {
                        i += 2;
                        (can_repeat, after_repeat) = (false, false);
                    } else {
                        return Err(self.escape_problem(e));
                    }
                }
                '[' => {
                    i = self.class(i)?;
                    (can_repeat, after_repeat) = (true, false);
                }
                '(' => {
                    if self.starts(i, "(?=") || self.starts(i, "(?!") {
                        return Err(self.refuse("lookahead", "Lookahead is not supported; use several patterns or a where stage instead."));
                    }
                    if self.starts(i, "(?<=") || self.starts(i, "(?<!") {
                        return Err(self.refuse("lookbehind", "Lookbehind is not supported; use several patterns or a where stage instead."));
                    }
                    if self.starts(i, "(?P=") {
                        return Err(self.refuse("a named backreference", "Backreferences are not supported; match the text itself instead."));
                    }
                    if self.starts(i, "(?#") {
                        return Err(self.refuse("a comment group (?#...)", "Remove the comment."));
                    }
                    if self.starts(i, "(?(") {
                        return Err(self.refuse("a conditional group", "Use several patterns (they are alternatives) instead."));
                    }
                    if self.starts(i, "(?>") {
                        return Err(self.refuse("an atomic group (?>...)", "Use an ordinary group (...) or (?:...)."));
                    }
                    if self.starts(i, "(?<") {
                        return Err(self.refuse("a named group (?<name>...)", "Name a group with (?P<name>...)."));
                    }
                    if self.starts(i, "(?P<") {
                        let close = (i + 4..n).find(|&k| self.chars[k] == '>');
                        let name = close.map(|k| self.slice(i + 4, k)).unwrap_or_default();
                        let valid = {
                            let cs: Vec<char> = name.chars().collect();
                            !cs.is_empty() && cs.len() <= 32 && (cs[0].is_ascii_alphabetic() || cs[0] == '_')
                                && cs.iter().all(|c| c.is_ascii_alphanumeric() || *c == '_')
                        };
                        if close.is_none() || !valid {
                            return Err(self.refuse("a group name that is not a letter or _ followed by letters, digits or _",
                                                   "Name a group like (?P<code>...)."));
                        }
                        if names.contains(&name) {
                            return Err(self.refuse(&format!("the group name '{name}' twice"), "Give each group its own name."));
                        }
                        names.push(name);
                        depth += 1;
                        i = close.unwrap() + 1;
                    } else if self.starts(i, "(?") {
                        // \(\?([A-Za-z]*)(?:-([A-Za-z]*))?([:)])
                        let mut k = i + 2;
                        let letters_from = |mut k: usize| {
                            while k < n && self.chars[k].is_ascii_alphabetic() {
                                k += 1;
                            }
                            k
                        };
                        let on_end = letters_from(k);
                        let on = self.slice(k, on_end);
                        k = on_end;
                        let mut off: Option<String> = None;
                        if self.at(k) == Some('-') {
                            let off_end = letters_from(k + 1);
                            off = Some(self.slice(k + 1, off_end));
                            k = off_end;
                        }
                        let end = match self.at(k) {
                            Some(e @ (':' | ')')) => e,
                            _ => {
                                return Err(self.refuse(
                                    "a group that starts '(?' but is not (?:...), (?P<name>...) or a flag group such as (?i) or (?-i:...)",
                                    "Write a literal ? after ( as \\?."))
                            }
                        };
                        let off_s = off.clone().unwrap_or_default();
                        let spec = match &off {
                            Some(o) => format!("{on}-{o}"),
                            None => on.clone(),
                        };
                        let letters: Vec<char> = on.chars().chain(off_s.chars()).collect();
                        for f in &letters {
                            if !"ims".contains(*f) {
                                return Err(self.refuse(&format!("the flag '{f}'"),
                                                       "Use the flags i (case-insensitive), m (^ and $ at line ends) and s (. matches a new line)."));
                            }
                        }
                        let mut unique = letters.clone();
                        unique.sort();
                        unique.dedup();
                        if (letters.is_empty() && end == ')') || (off.is_some() && off_s.is_empty()) || unique.len() != letters.len() {
                            return Err(self.refuse(&format!("the flag group '(?{spec}{end}'"), "Give each flag once, such as (?i), (?-i) or (?m-s:...)."));
                        }
                        i = k + 1;
                        if end == ':' {
                            depth += 1;
                        } else {
                            // A bare flag group: it applies to the rest of the enclosing group.
                            (can_repeat, after_repeat) = (false, false);
                            continue;
                        }
                    } else {
                        depth += 1;
                        i += 1;
                    }
                    (can_repeat, after_repeat) = (false, false);
                }
                ')' => {
                    if depth == 0 {
                        return Err(self.refuse("a ) that closes no group", "Escape a literal ) as \\)."));
                    }
                    depth -= 1;
                    i += 1;
                    (can_repeat, after_repeat) = (true, false);
                }
                '|' => {
                    i += 1;
                    (can_repeat, after_repeat) = (false, false);
                }
                '*' | '+' | '?' => {
                    if after_repeat {
                        if c == '?' && !lazy {
                            i += 1;
                            lazy = true;
                            continue;
                        }
                        if c == '+' && !lazy {
                            return Err(self.refuse("a possessive repetition such as a*+", "Use a greedy (a*) or lazy (a*?) repetition."));
                        }
                        return Err(self.refuse("a repetition of a repetition", "Group the repeated part first, such as (?:a*)*, or escape the character."));
                    }
                    if !can_repeat {
                        return Err(self.refuse(&format!("a {c} with nothing to repeat"), &format!("Escape a literal {c} as \\{c}.")));
                    }
                    i += 1;
                    (can_repeat, after_repeat, lazy) = (false, true, false);
                }
                '{' => {
                    // \{([0-9]+)(,([0-9]*))?\}
                    let digits_from = |mut k: usize| {
                        while k < n && self.chars[k].is_ascii_digit() {
                            k += 1;
                        }
                        k
                    };
                    let low_end = digits_from(i + 1);
                    let mut close = None;
                    let mut high: Option<String> = None;
                    if low_end > i + 1 {
                        match self.at(low_end) {
                            Some('}') => close = Some(low_end),
                            Some(',') => {
                                let high_end = digits_from(low_end + 1);
                                if self.at(high_end) == Some('}') {
                                    close = Some(high_end);
                                    high = Some(self.slice(low_end + 1, high_end));
                                }
                            }
                            _ => {}
                        }
                    }
                    let Some(close) = close else {
                        return Err(self.refuse("a { that is not a repetition such as {2}, {2,} or {2,5}", "Escape a literal { as \\{."));
                    };
                    if after_repeat {
                        return Err(self.refuse("a repetition of a repetition", "Group the repeated part first, such as (?:a*)*, or escape the character."));
                    }
                    if !can_repeat {
                        return Err(self.refuse("a { with nothing to repeat", "Escape a literal { as \\{."));
                    }
                    // Counts as Python reads them: arbitrarily large, so saturate.
                    let count = |s: &str| s.parse::<u64>().unwrap_or(u64::MAX);
                    let low = count(&self.slice(i + 1, low_end));
                    let high = high.filter(|h| !h.is_empty()).map(|h| count(&h));
                    if low.max(high.unwrap_or(0)) > MAX_REPEAT {
                        return Err(self.refuse(&format!("a repetition count above {MAX_REPEAT}"), &format!("Repeat at most {MAX_REPEAT} times.")));
                    }
                    if high.is_some_and(|h| h < low) {
                        return Err(self.refuse(&format!("the repetition {}, whose minimum is above its maximum", self.slice(i, close + 1)),
                                               "Give the smaller count first."));
                    }
                    i = close + 1;
                    (can_repeat, after_repeat, lazy) = (false, true, false);
                }
                ']' | '}' => return Err(self.refuse(&format!("an unescaped {c}"), &format!("Escape a literal {c} as \\{c}."))),
                '^' | '$' => {
                    i += 1;
                    (can_repeat, after_repeat) = (false, false);
                }
                _ => {
                    i += 1;
                    (can_repeat, after_repeat) = (true, false);
                }
            }
        }
        if depth > 0 {
            return Err(self.refuse("a group that is not closed", "Close every ( with a )."));
        }
        Ok(())
    }
}

/// Check a pattern (a JSON value from a text stage) against the shared syntax and compile it
/// as the server matches it: case-insensitive unless the pattern turns that off, a match
/// anywhere in the text.
pub fn check_pattern(pattern: &Value, where_: &str) -> Result<regex::Regex, Refusal> {
    let Value::String(p) = pattern else {
        return Err((format!("A pattern in {where_} is {}, not text.", crate::write::py_repr(pattern)),
                    "Give the pattern as a string, such as \"^E0[1-3]$\".".into()));
    };
    let len = p.chars().count();
    if len > MAX_PATTERN {
        return Err((format!("A pattern in {where_} is {len} characters long, over the limit of {MAX_PATTERN}."),
                    "Shorten the pattern, or split it into several patterns (they are alternatives).".into()));
    }
    Checker { pattern: p, chars: p.chars().collect(), where_ }.check()?;
    compile(p).map_err(|e| (format!("The pattern '{p}' in {where_} could not be compiled: {e}."), "Simplify the pattern.".into()))
}

/// A checked pattern compiled with the regex crate. The size limit is raised so the longest
/// patterns the syntax allows (1,000 characters, counts up to 1,000) compile.
pub fn compile(pattern: &str) -> Result<regex::Regex, regex::Error> {
    regex::RegexBuilder::new(&format!("(?i){pattern}")).size_limit(100 << 20).build()
}

// ----- the resolved form in api.json (subsets.py subset_json) --------------------------------

fn shared_scope() -> String {
    "shared".into()
}

/// subsets.py PRIVATE_PREFIX (step 5d): a private subset saved by its owner is held under this
/// prefix, its owner and its name.
pub(crate) const PRIVATE_PREFIX: &str = "#_private:";

pub(crate) fn private_key(owner: &str, name: &str) -> String {
    format!("{PRIVATE_PREFIX}{owner}:{name}")
}

/// subsets.py private_key_ok: whether `name` is the key of a private subset with this definition.
pub(crate) fn private_key_ok(name: &str, spec: &Value) -> bool {
    let Some(owner) = spec.get("owner").and_then(Value::as_str) else { return false };
    let prefix = private_key(owner, "");
    spec.get("scope").and_then(Value::as_str) == Some("private") && crate::meta::normalise(name).starts_with(&crate::meta::normalise(&prefix))
        && name.chars().count() > prefix.chars().count()
}

/// subsets.py subset_label: the name its owner knows a subset by.
pub(crate) fn subset_label(s: &SubsetDef) -> String {
    if let (true, Some(owner)) = (s.scope == "private", &s.owner) {
        let prefix = private_key(owner, "");
        if crate::meta::normalise(&s.name).starts_with(&crate::meta::normalise(&prefix)) {
            return s.name.chars().skip(prefix.chars().count()).collect();
        }
    }
    s.name.clone()
}

#[derive(Deserialize, Clone, Debug)]
pub struct SubsetDef {
    pub name: String,
    pub standard: bool,
    /// "shared" (absent in api.json) or "private"; enforced from milestone 10.
    #[serde(default = "shared_scope")]
    pub scope: String,
    #[serde(default)]
    pub owner: Option<String>,
    /// A rule's target names this subset, so it cannot change while the model runs (8a.1).
    #[serde(default)]
    pub in_rules: bool,
    /// The definition as written (model subsets; saved ones), reported as what a save replaced.
    #[serde(default)]
    pub spec: Value,
    #[serde(default)]
    pub description: String,
    pub hierarchy: Option<HierarchyStage>,
    pub text: Option<TextStage>,
    #[serde(rename = "where")]
    pub where_: Option<Value>,
    pub data: Option<DataStage>,
    pub picklist: Option<PicklistStage>,
    pub sort: Option<SortStage>,
}

#[derive(Deserialize, Clone, Debug)]
pub struct HierarchyStage {
    pub start: String,
    pub element: Option<u32>,
    pub depth: Option<u64>,
    pub leaves: bool,
    pub totals: bool,
    pub level: Option<u64>,
    pub root: Option<u32>,
}

#[derive(Deserialize, Clone, Debug)]
pub struct TextStage {
    pub patterns: Vec<String>,
    pub attribute: Option<u32>,
    /// The patterns compiled, when api.json is loaded (Meta::load).
    #[serde(skip)]
    pub compiled: Vec<regex::Regex>,
}

#[derive(Deserialize, Clone, Debug)]
pub struct DataStage {
    pub cube: String,
    pub cell: Vec<i64>,
    pub op: String,
    pub value: Value,
}

#[derive(Deserialize, Clone, Debug)]
pub struct PicklistStage {
    pub elements: Vec<u32>,
    pub mode: String,
}

#[derive(Deserialize, Clone, Debug)]
pub struct SortStage {
    pub by: String,
    pub descending: bool,
    pub attribute: Option<u32>,
    pub cube: Option<String>,
    pub cell: Option<Vec<i64>>,
}

// ----- evaluation (subsets.py members) ------------------------------------------------------

/// A sort key: a number or lowered text; None (empty) sorts last.
#[derive(Clone)]
enum SortKey {
    Num(Dec),
    Text(String),
}

fn cmp_keys(a: &SortKey, b: &SortKey) -> Ordering {
    match (a, b) {
        (SortKey::Num(x), SortKey::Num(y)) => x.cmp_value(y),
        (SortKey::Text(x), SortKey::Text(y)) => x.cmp(y),
        (SortKey::Num(_), SortKey::Text(_)) => Ordering::Less,
        (SortKey::Text(_), SortKey::Num(_)) => Ordering::Greater,
    }
}

/// subsets.py _number: a cell value as a number, or None for empty or text.
fn number(v: Option<V>) -> Option<Dec> {
    match v? {
        V::Fixed(n, s) => Some(Dec::scaled(n, s)),
        V::Float(f) => match Dec::parse(&crate::dec::py_float_repr(f)) {
            Some(crate::dec::Parsed::Finite(d)) => Some(d),
            _ => None,
        },
        V::Text(_) => None,
    }
}

/// subsets.py _distances: breadth-first from start, each element reached in the order reached,
/// with its fewest steps.
fn distances(start: u32, step: impl Fn(u32) -> Vec<u32>) -> Vec<(u32, u64)> {
    let mut seen: HashSet<u32> = HashSet::from([start]);
    let mut out = vec![(start, 0)];
    let mut k = 0;
    while k < out.len() {
        let (e, d) = out[k];
        for next in step(e) {
            if seen.insert(next) {
                out.push((next, d + 1));
            }
        }
        k += 1;
    }
    out
}

/// A dimension's tree as the hierarchy stage walks it: the server's DimMeta, and the compiler's
/// dimension (which evaluates the subsets a rule's target names).
pub trait Tree {
    fn size(&self) -> usize;
    fn children_of(&self, e: u32) -> Vec<u32>;
    fn parents_of(&self, e: u32) -> Vec<u32>;
    fn leaf(&self, e: u32) -> bool {
        self.children_of(e).is_empty()
    }
    /// 8b: a deleted element, in no subset.
    fn gone(&self, _e: u32) -> bool {
        false
    }
}

impl Tree for DimMeta {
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

/// subsets.py levels: 0 for a leaf, else one more than its highest child.
fn levels<T: Tree + ?Sized>(dim: &T) -> Vec<u64> {
    fn level<T: Tree + ?Sized>(dim: &T, e: u32, memo: &mut Vec<Option<u64>>) -> u64 {
        if let Some(l) = memo[e as usize] {
            return l;
        }
        let children = dim.children_of(e);
        let l = if children.is_empty() { 0 } else { 1 + children.iter().map(|&c| level(dim, c, memo)).max().unwrap() };
        memo[e as usize] = Some(l);
        l
    }
    let mut memo = vec![None; dim.size()];
    (0..dim.size() as u32).map(|e| level(dim, e, &mut memo)).collect()
}

/// subsets.py _hierarchy.
fn hierarchy<T: Tree + ?Sized>(dim: &T, stage: Option<&HierarchyStage>) -> Vec<u32> {
    let n = dim.size();
    let Some(h) = stage else { return (0..n as u32).filter(|&e| !dim.gone(e)).collect() };
    let within = |dist: &[(u32, u64)]| -> HashMap<u32, u64> { dist.iter().copied().collect() };
    let mut ids: Vec<u32> = match h.start.as_str() {
        "all" => (0..n as u32).filter(|&e| !dim.gone(e)).collect(),
        "below" => {
            let anchor = h.element.expect("below names an element");
            let dist = within(&distances(anchor, |e| dim.children_of(e)));
            // Preorder, each element at its first appearance.
            let mut order = Vec::new();
            let mut seen = vec![false; n];
            let mut stack: Vec<(u32, usize)> = Vec::new();
            seen[anchor as usize] = true;
            order.push(anchor);
            stack.push((anchor, 0));
            while let Some((e, k)) = stack.pop() {
                let children = dim.children_of(e);
                if k < children.len() {
                    stack.push((e, k + 1));
                    let c = children[k];
                    if !seen[c as usize] {
                        seen[c as usize] = true;
                        order.push(c);
                        stack.push((c, 0));
                    }
                }
            }
            order.into_iter().filter(|e| h.depth.map_or(true, |d| dist[e] <= d)).collect()
        }
        _ => {
            let anchor = h.element.expect("above names an element");
            let allowed: Option<Vec<bool>> = h.root.map(|r| {
                let mut inside = vec![false; n];
                let mut stack = vec![r];
                while let Some(x) = stack.pop() {
                    if !std::mem::replace(&mut inside[x as usize], true) {
                        stack.extend(dim.children_of(x));
                    }
                }
                inside
            });
            let step = |e: u32| -> Vec<u32> {
                dim.parents_of(e).into_iter().filter(|p| allowed.as_ref().map_or(true, |a| a[*p as usize])).collect()
            };
            distances(anchor, step).into_iter().filter(|(_, d)| h.depth.map_or(true, |x| *d <= x)).map(|(e, _)| e).collect()
        }
    };
    if h.leaves {
        ids.retain(|&e| dim.leaf(e));
    }
    if h.totals {
        ids.retain(|&e| !dim.leaf(e));
    }
    if let Some(level) = h.level {
        let lv = levels(dim);
        ids.retain(|&e| lv[e as usize] == level);
    }
    ids
}

/// subsets.py changes_with: what a subset's members can change with, or None when only
/// structure decides them (a sort changes only their order).
pub fn changes_with(s: &SubsetDef) -> Option<&'static str> {
    if s.where_.is_some() || s.text.as_ref().is_some_and(|t| t.attribute.is_some()) {
        return Some("attribute values");
    }
    if s.data.is_some() {
        return Some("cell values");
    }
    None
}

/// subsets.py fixed_members: the members of a subset only structure decides, in definition order.
pub fn fixed_members<T: Tree + ?Sized>(dim: &T, s: &SubsetDef, name: impl Fn(u32) -> String) -> Vec<u32> {
    let mut ids = hierarchy(dim, s.hierarchy.as_ref());
    if let Some(t) = &s.text {
        let compiled: Vec<regex::Regex> = t.patterns.iter().map(|p| compile(p).expect("checked when defined")).collect();
        ids.retain(|&e| compiled.iter().any(|r| r.is_match(&name(e))));
    }
    if let Some(p) = &s.picklist {
        ids = pick(ids, p);
    }
    ids.sort_unstable();
    ids
}

/// subsets.py members' picklist stage.
fn pick(ids: Vec<u32>, p: &PicklistStage) -> Vec<u32> {
    let present: HashSet<u32> = ids.iter().copied().collect();
    let picks: HashSet<u32> = p.elements.iter().copied().collect();
    match p.mode.as_str() {
        "only" => p.elements.iter().copied().filter(|e| present.contains(e)).collect(),
        "add_front" => p.elements.iter().copied().chain(ids.into_iter().filter(|e| !picks.contains(e))).collect(),
        _ => ids.into_iter().filter(|e| !picks.contains(e)).chain(p.elements.iter().copied()).collect(),
    }
}

/// Sort by key, stable, empty values last in either direction (subsets.py _sort).
fn sort_keyed(ids: &[u32], key: impl Fn(u32) -> Option<SortKey>, descending: bool) -> Vec<u32> {
    let keyed: Vec<(u32, Option<SortKey>)> = ids.iter().map(|&e| (e, key(e))).collect();
    let mut filled: Vec<(u32, SortKey)> = keyed.iter().filter_map(|(e, k)| k.clone().map(|k| (*e, k))).collect();
    if descending {
        filled.sort_by(|a, b| cmp_keys(&b.1, &a.1));
    } else {
        filled.sort_by(|a, b| cmp_keys(&a.1, &b.1));
    }
    filled.into_iter().map(|x| x.0).chain(keyed.iter().filter(|x| x.1.is_none()).map(|x| x.0)).collect()
}

impl<K: Key> Api<K> {
    fn cube_named(&self, name: &str) -> usize {
        self.meta.cubes.iter().position(|c| c.name == name).expect("a subset's cube exists")
    }

    /// The values a data stage or value sort reads: cell with its open position set to each
    /// element, read together (totals summed in one scan, as read_slice reads its rows).
    fn stage_values(&self, overlay: Option<u32>, c: usize, cell: &[i64], ids: &[u32]) -> crate::api::Res<Vec<Option<Dec>>> {
        let pos = cell.iter().position(|&x| x < 0).expect("the subset's own position is open");
        let base: Vec<u32> = cell.iter().map(|&x| x.max(0) as u32).collect();
        Ok(self.grid(overlay, c, &base, pos, ids, None, &[None])?.into_iter().map(number).collect())
    }

    /// subsets.py members: the subset's elements of dimension di, in order, as the base or a
    /// sandbox (`overlay`) sees its attributes and data.
    pub(crate) fn subset_members(&self, di: usize, s: &SubsetDef, overlay: Option<u32>) -> crate::api::Res<Vec<u32>> {
        let dim = &self.meta.dimensions[di];
        let mut ids = hierarchy(dim, s.hierarchy.as_ref());
        if let Some(t) = &s.text {
            let ac = t.attribute.map(|_| self.attribute_cube(di));
            ids.retain(|&e| {
                let text: Option<String> = match (t.attribute, ac) {
                    (Some(aid), Some(ac)) => match self.value(overlay, ac, &[e, aid]) {
                        Some(V::Text(id)) => Some(crate::text::get(id).to_string()),
                        Some(V::Fixed(n, sc)) => Some(Dec::scaled(n, sc).to_py_string()),
                        Some(V::Float(f)) => Some(crate::dec::py_float_repr(f)),
                        None => None,
                    },
                    _ => Some(dim.elements[e as usize].name.clone()),
                };
                text.is_some_and(|x| t.compiled.iter().any(|r| r.is_match(&x)))
            });
        }
        if let Some(w) = &s.where_ {
            let kinds: Vec<(String, String)> = dim.attr_kinds();
            let tests = crate::api::parse_where(&dim.name, &kinds, w).expect("checked when the model was compiled");
            ids = self.where_filter(di, &tests, ids, overlay);
        }
        if let Some(d) = &s.data {
            let c = self.cube_named(&d.cube);
            let values = self.stage_values(overlay, c, &d.cell, &ids)?;
            let mut scored: Vec<(u32, Dec)> = ids.iter().zip(values).filter_map(|(&e, v)| v.map(|v| (e, v))).collect();
            ids = match d.op.as_str() {
                "top" => {
                    scored.sort_by(|a, b| b.1.cmp_value(&a.1));
                    scored.into_iter().take(d.value.as_u64().unwrap_or(0) as usize).map(|x| x.0).collect()
                }
                op => {
                    let Some(crate::dec::Parsed::Finite(arg)) = Dec::parse(d.value.as_str().unwrap_or("")) else { unreachable!("checked when compiled") };
                    let want = if op == "above" { Ordering::Greater } else { Ordering::Less };
                    scored.into_iter().filter(|(_, v)| v.cmp_value(&arg) == want).map(|x| x.0).collect()
                }
            };
        }
        if let Some(p) = &s.picklist {
            ids = pick(ids, p);
        }
        if let Some(o) = &s.sort {
            ids = match o.by.as_str() {
                "definition" => {
                    let mut sorted = ids;
                    sorted.sort_unstable();
                    if o.descending {
                        sorted.reverse();
                    }
                    sorted
                }
                "name" => sort_keyed(&ids, |e| Some(SortKey::Text(dim.elements[e as usize].name.to_lowercase())), o.descending),
                "attribute" => {
                    let (ac, aid) = (self.attribute_cube(di), o.attribute.expect("an attribute"));
                    let numeric = dim.attributes[aid as usize].1 == "numeric";
                    sort_keyed(&ids, |e| match self.value(overlay, ac, &[e, aid]) {
                        None => None,
                        Some(V::Text(id)) if !numeric => Some(SortKey::Text(crate::text::get(id).to_lowercase())),
                        v => number(v).map(SortKey::Num),
                    }, o.descending)
                }
                _ => {
                    let c = self.cube_named(o.cube.as_deref().expect("a cube"));
                    let values: HashMap<u32, Option<Dec>> = ids.iter().copied().zip(self.stage_values(overlay, c, o.cell.as_deref().expect("a cell"), &ids)?).collect();
                    sort_keyed(&ids, |e| values[&e].clone().map(SortKey::Num), o.descending)
                }
            };
        }
        Ok(ids)
    }

    /// subsets.py find_subset: a subset of dimension di by name.
    pub(crate) fn find_subset_in<'a>(&self, di: usize, name: &Value, pool: &'a [SubsetDef]) -> crate::api::Res<&'a SubsetDef> {
        let dim = &self.meta.dimensions[di];
        let shown = crate::compile::py_str_pub(name);
        let key = crate::meta::normalise(&shown);
        if let Some(s) = pool.iter().find(|s| crate::meta::normalise(&s.name) == key) {
            return Ok(s);
        }
        let names: Vec<String> = pool.iter().map(|s| s.name.clone()).collect();
        let near = crate::meta::closest(&shown, &names, 5);
        Err(crate::api::api_err(format!("Dimension '{}' has no subset '{shown}'.", dim.name), if near.is_empty() { names } else { near },
                                "Use one of its subsets (listed); describe_model lists every dimension's subsets."))
    }
}
