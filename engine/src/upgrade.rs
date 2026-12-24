// SPDX-License-Identifier: AGPL-3.0-only
//! niisa upgrade MODEL_DIR [--dry-run]: rewrites a format 0 model document as format 1.
//!
//! - "format": 1 goes first.
//! - Rule levels are written in words (`at leaf_only:` becomes `for leaves:`), and
//!   `safe_div(a, b)` becomes `a / b`, bracketed where precedence needs it, so the rule
//!   compiles to the same expression.
//! - Element attributes that no declaration covers (free-form metadata in format 0) are
//!   declared: numeric with the most decimals any value has when every value is a number,
//!   text when every value is text.
//! - Keys format 1 does not know are refused, not dropped: the person decides what they meant.
//!
//! The upgraded document must compile. The original is kept as model.format0.json.

use crate::compile::{parse_model, rule_header, DOC_KEYS_PUB as DOC_KEYS};
use serde_json::{json, Map, Value};
use std::path::Path;

const LEVEL_WORDS: [(&str, &str); 3] = [("leaf_only", "leaves"), ("totals_only", "totals"), ("all_levels", "all")];

fn word_char(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

/// The end (exclusive) of the bracketed reference starting at chars[i] == '['.
fn skip_ref(chars: &[char], i: usize) -> usize {
    chars[i..].iter().position(|&c| c == ']').map_or(chars.len(), |p| i + p + 1)
}

/// Split the text between a call's brackets at its top-level commas.
fn split_args(chars: &[char]) -> Vec<String> {
    let (mut out, mut cur, mut depth, mut i) = (Vec::new(), String::new(), 0, 0);
    while i < chars.len() {
        let c = chars[i];
        if c == '[' {
            let end = skip_ref(chars, i);
            cur.extend(&chars[i..end]);
            i = end;
            continue;
        }
        match c {
            '(' => depth += 1,
            ')' => depth -= 1,
            ',' if depth == 0 => {
                out.push(std::mem::take(&mut cur));
                i += 1;
                continue;
            }
            _ => {}
        }
        cur.push(c);
        i += 1;
    }
    out.push(cur);
    out
}

/// Has the expression a top-level + or - between terms (not a leading sign)?
fn has_sum(text: &str) -> bool {
    let chars: Vec<char> = text.trim().chars().collect();
    let (mut depth, mut i, mut operand) = (0, 0, false);
    while i < chars.len() {
        let c = chars[i];
        if c == '[' {
            i = skip_ref(&chars, i);
            operand = true;
            continue;
        }
        match c {
            '(' => depth += 1,
            ')' => {
                depth -= 1;
                operand = true;
            }
            '+' | '-' if depth == 0 && operand => return true,
            '+' | '-' | '*' | '/' | ',' => operand = false,
            c if c.is_whitespace() => {}
            _ => operand = true,
        }
        i += 1;
    }
    false
}

/// A single reference, number, or bracketed expression: needs no brackets of its own.
fn is_atom(text: &str) -> bool {
    let t = text.trim();
    if t.chars().all(|c| c.is_ascii_digit() || c == '.') && !t.is_empty() {
        return true;
    }
    let chars: Vec<char> = t.chars().collect();
    if t.ends_with(']') {
        // [..] or Cube![..], with nothing after the reference.
        if let Some(open) = t.find('[') {
            let before = t[..open].trim_end();
            let whole = skip_ref(&chars, t[..open].chars().count()) == chars.len();
            return whole && (before.is_empty() || before.ends_with('!'));
        }
    }
    if t.starts_with('(') {
        let mut depth = 0;
        let mut i = 0;
        while i < chars.len() {
            match chars[i] {
                '[' => {
                    i = skip_ref(&chars, i);
                    continue;
                }
                '(' => depth += 1,
                ')' => {
                    depth -= 1;
                    if depth == 0 {
                        return i == chars.len() - 1;
                    }
                }
                _ => {}
            }
            i += 1;
        }
    }
    false
}

/// Rewrite every safe_div(a, b) in an expression as a / b, bracketed so precedence keeps the
/// same expression. `whole`: the text is a rule's entire expression.
fn rewrite_division(text: &str, whole: bool) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::new();
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if c == '[' {
            let end = skip_ref(&chars, i);
            out.extend(&chars[i..end]);
            i = end;
            continue;
        }
        let starts_word = word_char(c) && (i == 0 || !word_char(chars[i - 1]));
        if starts_word {
            let mut j = i;
            while j < chars.len() && word_char(chars[j]) {
                j += 1;
            }
            let word: String = chars[i..j].iter().collect();
            let mut k = j;
            while k < chars.len() && chars[k].is_whitespace() {
                k += 1;
            }
            if word.eq_ignore_ascii_case("safe_div") && k < chars.len() && chars[k] == '(' {
                // The matching ')', skipping references.
                let (mut depth, mut m) = (0, k);
                while m < chars.len() {
                    match chars[m] {
                        '[' => {
                            m = skip_ref(&chars, m);
                            continue;
                        }
                        '(' => depth += 1,
                        ')' => {
                            depth -= 1;
                            if depth == 0 {
                                break;
                            }
                        }
                        _ => {}
                    }
                    m += 1;
                }
                let args = if m < chars.len() { split_args(&chars[k + 1..m]) } else { vec![] };
                if args.len() == 2 {
                    let num = rewrite_division(&args[0], false).trim().to_string();
                    let den = rewrite_division(&args[1], false).trim().to_string();
                    let num = if has_sum(&num) { format!("({num})") } else { num };
                    let den = if is_atom(&den) { den } else { format!("({den})") };
                    let call_is_whole = whole && out.trim().is_empty() && chars[m + 1..].iter().all(|c| c.is_whitespace());
                    if call_is_whole {
                        out.push_str(&format!("{num} / {den}"));
                    } else {
                        out.push_str(&format!("({num} / {den})"));
                    }
                    i = m + 1;
                    continue;
                }
            }
            out.push_str(&word);
            i = j;
            continue;
        }
        out.push(c);
        i += 1;
    }
    out
}

/// A format 0 rule in format 1, or None when its header cannot be read (compile then says why).
pub fn upgrade_rule(text: &str) -> Option<String> {
    let (name, level, body) = rule_header(text, "at")?;
    let word = LEVEL_WORDS.iter().find(|w| w.0 == level)?.1;
    Some(format!("rule {name} for {word}: {}", upgrade_body(&body)))
}

fn upgrade_body(body: &str) -> String {
    // target = expression: rewrite the expression only.
    let chars: Vec<char> = body.chars().collect();
    let mut i = 0;
    while i < chars.len() && chars[i] != '=' {
        if chars[i] == '[' {
            i = skip_ref(&chars, i);
            continue;
        }
        i += 1;
    }
    if i >= chars.len() {
        return body.to_string();
    }
    let target: String = chars[..i].iter().collect();
    let expr: String = chars[i + 1..].iter().collect();
    format!("{}= {}", target, rewrite_division(expr.trim(), true))
}

const DIMENSION_KEYS: [&str; 8] = ["name", "description", "hierarchies", "consolidations", "elements", "attributes", "default", "subsets"];
const ELEMENT_KEYS: [&str; 5] = ["description", "unit", "type", "aliases", "attributes"];
const CUBE_KEYS: [&str; 7] = ["name", "description", "kind", "dimensions", "type_dimensions", "rules", "default_type"];

fn unknown_keys(v: &Value, allowed: &[&str], place: &str, out: &mut Vec<String>) {
    if let Some(m) = v.as_object() {
        for k in m.keys().filter(|k| !allowed.contains(&k.as_str())) {
            out.push(format!("{place}: '{k}'"));
        }
    }
}

/// Decimal places of a JSON number as written (1.50 is read as 1.5: one place).
fn places(n: &serde_json::Number) -> usize {
    let t = n.to_string();
    t.split_once('.').map_or(0, |(_, f)| f.trim_end_matches(|c: char| !c.is_ascii_digit()).len())
}

/// The format 1 document and what changed, or why it cannot be upgraded.
pub fn upgrade_doc(doc: &Value) -> Result<(Value, Value), Value> {
    let Some(top) = doc.as_object() else {
        return Err(json!({"error": "ModelError", "problem": "model.json is not a JSON object."}));
    };
    if top.get("format").is_some() {
        return Ok((doc.clone(), json!({"format": top["format"], "unchanged": true})));
    }
    let mut unknown = Vec::new();
    unknown_keys(doc, &DOC_KEYS, "the model document", &mut unknown);
    let mut dims = top.get("dimensions").cloned().unwrap_or(json!([]));
    let mut declared = Map::new();
    for dim in dims.as_array_mut().into_iter().flatten() {
        let dname = dim.get("name").and_then(Value::as_str).unwrap_or("?").to_string();
        unknown_keys(dim, &DIMENSION_KEYS, &format!("dimension '{dname}'"), &mut unknown);
        let mut found: Vec<(String, Vec<Value>)> = Vec::new();
        if let Some(Value::Object(elements)) = dim.get("elements") {
            for (ename, meta) in elements {
                unknown_keys(meta, &ELEMENT_KEYS, &format!("element '{ename}' of '{dname}'"), &mut unknown);
                if let Some(Value::Object(attrs)) = meta.get("attributes") {
                    for (a, v) in attrs {
                        match found.iter_mut().find(|f| &f.0 == a) {
                            Some(f) => f.1.push(v.clone()),
                            None => found.push((a.clone(), vec![v.clone()])),
                        }
                    }
                }
            }
        }
        let has_declarations = dim.get("attributes").is_some_and(|a| a.as_object().is_some_and(|m| !m.is_empty()));
        if has_declarations || found.is_empty() {
            continue;
        }
        let mut decls = Map::new();
        for (a, values) in &found {
            let filled: Vec<&Value> = values.iter().filter(|v| !v.is_null() && *v != "").collect();
            let decl = if filled.iter().all(|v| v.is_number()) {
                let n = filled.iter().filter_map(|v| v.as_number()).map(places).max().unwrap_or(0);
                json!({"kind": "numeric", "type": format!("fixed({n})")})
            } else if filled.iter().all(|v| v.is_string()) {
                json!({"kind": "text"})
            } else {
                return Err(json!({"error": "ModelError",
                    "problem": format!("Attribute '{a}' of '{dname}' mixes kinds of value, so upgrade cannot tell whether it is text or numeric."),
                    "suggestion": "Make its values all text or all numbers, or declare it under the dimension's \"attributes\", then upgrade again."}));
            };
            decls.insert(a.clone(), decl);
        }
        declared.insert(dname, Value::Object(decls.clone()));
        dim["attributes"] = Value::Object(decls);
    }
    let mut cubes = top.get("cubes").cloned().unwrap_or(json!([]));
    let mut rewritten = 0;
    for cube in cubes.as_array_mut().into_iter().flatten() {
        let cname = cube.get("name").and_then(Value::as_str).unwrap_or("?").to_string();
        unknown_keys(cube, &CUBE_KEYS, &format!("cube '{cname}'"), &mut unknown);
        if let Some(Value::Array(rules)) = cube.get_mut("rules") {
            for r in rules.iter_mut() {
                if let Some(new) = r.as_str().and_then(upgrade_rule) {
                    *r = json!(new);
                    rewritten += 1;
                }
            }
        }
    }
    if !unknown.is_empty() {
        return Err(json!({"error": "ModelError",
            "problem": format!("Format 1 does not know these keys: {}.", unknown.join(", ")),
            "suggestion": "Remove each key, or rename it to the format 1 key it was meant to be (docs/model-format.md), then upgrade again."}));
    }
    let mut out = Map::new();
    out.insert("format".into(), json!(1));
    for (k, v) in top {
        out.insert(k.clone(), match k.as_str() {
            "dimensions" => dims.clone(),
            "cubes" => cubes.clone(),
            _ => v.clone(),
        });
    }
    let upgraded = Value::Object(out);
    parse_model(&upgraded).map_err(|e| {
        let mut e = e.to_json();
        e["problem"] = json!(format!("The upgraded model does not compile: {}", e["problem"].as_str().unwrap_or_default()));
        e
    })?;
    Ok((upgraded, json!({"format": 1, "rules_rewritten": rewritten, "attributes_declared": declared})))
}

/// niisa upgrade: rewrite MODEL_DIR/model.json as format 1, keeping the original beside it.
pub fn upgrade_dir(model_dir: &Path, dry_run: bool) -> Result<Value, Value> {
    let path = if model_dir.is_dir() { model_dir.join("model.json") } else { model_dir.to_path_buf() };
    let text = std::fs::read_to_string(&path).map_err(|e| json!({"error": "IOError", "problem": format!("{}: {e}", path.display())}))?;
    let doc: Value = serde_json::from_str(&text).map_err(|e| json!({"error": "JSONError", "problem": format!("{}: {e}", path.display())}))?;
    let (upgraded, mut report) = upgrade_doc(&doc)?;
    if report.get("unchanged").is_some() || dry_run {
        if dry_run {
            report["model.json"] = upgraded;
        }
        return Ok(report);
    }
    let backup = path.with_file_name("model.format0.json");
    let io = |e: std::io::Error| json!({"error": "IOError", "problem": e.to_string()});
    std::fs::write(&backup, &text).map_err(io)?;
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, serde_json::to_string_pretty(&upgraded).unwrap() + "\n").map_err(io)?;
    std::fs::rename(&tmp, &path).map_err(io)?;
    report["backup"] = json!(backup.display().to_string());
    Ok(report)
}
