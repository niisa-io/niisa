// SPDX-License-Identifier: AGPL-3.0-only
//! A ready-to-file issue (0.2 item 10, `report_issue` and `niisa report`; the user, Dec 29). When
//! an agent hits a problem it hands on a report a person can file as it is: the version, the
//! model's shape (dimensions with their sizes and levels, cubes, rules), the failing call and
//! niisa's answer, and for server admins the latest warnings in the server's log. Element names
//! appear only where the call or its answer named them, unless include_elements adds the
//! outlines; cell values only with include_values. It sends nothing: there is no telemetry.

use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::Mutex;

/// Each session's last refused call (tool, arguments, answer, when), for last_error.
static LAST: Mutex<Option<HashMap<String, Value>>> = Mutex::new(None);

/// Keep a refused call as session `sid`'s last error.
pub fn remember(sid: u64, tool: &str, args: &Value, result: &Value) {
    if tool == "report_issue" {
        return;
    }
    let text = result["content"][0]["text"].as_str().unwrap_or("null");
    let answer: Value = serde_json::from_str(text).unwrap_or_else(|_| json!(text));
    let mut g = LAST.lock().unwrap_or_else(|p| p.into_inner());
    let all = g.get_or_insert_with(HashMap::new);
    if all.len() > 1000 {
        all.clear();
    }
    all.insert(format!("s{sid}"), json!({"tool": tool, "arguments": args, "answer": answer, "at": crate::log::now_iso()}));
}

/// This session's last refused call, if it had one.
pub fn last() -> Option<Value> {
    let sid = crate::sessions::caller().0["session"].as_u64()?;
    LAST.lock().unwrap_or_else(|p| p.into_inner()).as_ref().and_then(|all| all.get(&format!("s{sid}")).cloned())
}

fn n(x: usize) -> String {
    let s = x.to_string();
    let mut out = String::new();
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// A dimension's elements, its parents' children, and its roots (from a model document).
fn tree(d: &Value) -> (Vec<String>, BTreeMap<String, Vec<String>>, Vec<String>) {
    let names: Vec<String> = match &d["elements"] {
        Value::Object(o) => o.keys().cloned().collect(),
        Value::Array(a) => a.iter().filter_map(|e| e.as_str().map(String::from).or_else(|| e["name"].as_str().map(String::from))).collect(),
        _ => Vec::new(),
    };
    let mut kids: BTreeMap<String, Vec<String>> = BTreeMap::new();
    if let Some(o) = d["consolidations"].as_object() {
        for (p, cs) in o {
            kids.insert(p.clone(), cs.as_array().map(|a| a.iter().filter_map(|c| c.as_str().map(String::from).or_else(|| c["name"].as_str().map(String::from))).collect()).unwrap_or_default());
        }
    }
    // hierarchies as indented outlines, two spaces a level: {"Main": ["All", "  G0", "    P00", ...]}
    let mut names = names;
    let mut known: HashSet<String> = names.iter().cloned().collect();
    for lines in d["hierarchies"].as_object().into_iter().flat_map(|o| o.values()) {
        let mut stack: Vec<(usize, String)> = Vec::new();
        for line in lines.as_array().into_iter().flatten().filter_map(Value::as_str) {
            let level = (line.len() - line.trim_start().len()) / 2;
            let name = line.trim().to_string();
            while stack.last().is_some_and(|(l, _)| *l >= level) {
                stack.pop();
            }
            if let Some((_, parent)) = stack.last() {
                let cs = kids.entry(parent.clone()).or_default();
                if !cs.contains(&name) {
                    cs.push(name.clone());
                }
            }
            if known.insert(name.clone()) {
                names.push(name.clone());
            }
            stack.push((level, name));
        }
    }
    let children: HashSet<&String> = kids.values().flatten().collect();
    let roots = names.iter().filter(|e| !children.contains(e)).cloned().collect();
    (names, kids, roots)
}

fn depth(e: &str, kids: &BTreeMap<String, Vec<String>>, seen: &mut HashSet<String>) -> usize {
    if !seen.insert(e.to_string()) {
        return 1;
    }
    1 + kids.get(e).map_or(0, |cs| cs.iter().map(|c| depth(c, kids, seen)).max().unwrap_or(0))
}

fn outline(e: &str, kids: &BTreeMap<String, Vec<String>>, level: usize, out: &mut Vec<String>, seen: &mut HashSet<String>) {
    if out.len() >= 2000 {
        return;
    }
    out.push(format!("{}{e}", "  ".repeat(level)));
    if seen.insert(e.to_string()) {
        for c in kids.get(e).into_iter().flatten() {
            outline(c, kids, level + 1, out, seen);
        }
    }
}

/// The model's shape as Markdown: dimensions with sizes and levels (outlines with include_elements),
/// cubes with their dimensions, and their rules.
pub fn shape(doc: &Value, include_elements: bool) -> String {
    let mut s = String::new();
    s.push_str("### Dimensions\n\n");
    for d in doc["dimensions"].as_array().into_iter().flatten() {
        let name = d["name"].as_str().unwrap_or("?");
        if name.starts_with("#_") {
            continue;
        }
        let (names, kids, roots) = tree(d);
        let leaves = names.iter().filter(|e| !kids.contains_key(*e)).count();
        let levels = roots.iter().map(|r| depth(r, &kids, &mut HashSet::new())).max().unwrap_or(0);
        let attrs: Vec<String> = d["attributes"].as_object().map(|o| o.iter().map(|(k, v)| match v["kind"].as_str() {
            Some(kind) => format!("{k} ({kind})"),
            None => k.clone(),
        }).collect()).unwrap_or_default();
        s.push_str(&format!("- **{name}**: {} elements, {} leaves, {levels} level{}{}\n", n(names.len()), n(leaves), if levels == 1 { "" } else { "s" },
                            if attrs.is_empty() { String::new() } else { format!("; attributes {}", attrs.join(", ")) }));
        if include_elements {
            let mut lines = Vec::new();
            let mut seen = HashSet::new();
            for r in &roots {
                outline(r, &kids, 0, &mut lines, &mut seen);
            }
            let cut = lines.len() >= 2000;
            s.push_str(&format!("\n```text\n{}\n{}```\n\n", lines.join("\n"), if cut { "(first 2,000 lines)\n" } else { "" }));
        }
    }
    s.push_str("\n### Cubes\n\n");
    let mut rules = String::new();
    for c in doc["cubes"].as_array().into_iter().flatten() {
        let name = c["name"].as_str().unwrap_or("?");
        let dims: Vec<&str> = c["dimensions"].as_array().map(|a| a.iter().filter_map(Value::as_str).collect()).unwrap_or_default();
        let rs: Vec<&str> = c["rules"].as_array().map(|a| a.iter().filter_map(|r| r["rule"].as_str().or(r.as_str())).collect()).unwrap_or_default();
        s.push_str(&format!("- **{name}**: {}{}{}\n", dims.join(" × "),
                            c["default_type"].as_str().map_or(String::new(), |t| format!(", {t}")),
                            if rs.is_empty() { String::new() } else { format!(", {} rule{}", rs.len(), if rs.len() == 1 { "" } else { "s" }) }));
        if !rs.is_empty() {
            rules.push_str(&format!("{name}:\n{}\n\n", rs.iter().map(|r| format!("  {r}")).collect::<Vec<_>>().join("\n")));
        }
    }
    if !rules.is_empty() {
        s.push_str(&format!("\n### Rules\n\n```text\n{}```\n", rules.trim_end().to_string() + "\n"));
    }
    if let Some(links) = doc["links"].as_array().filter(|l| !l.is_empty()) {
        s.push_str(&format!("\n### Links\n\n{} link{} from other models.\n", links.len(), if links.len() == 1 { "" } else { "s" }));
    }
    s
}

fn block(v: &Value) -> String {
    let text = serde_json::to_string_pretty(v).unwrap_or_default();
    let cut: String = text.chars().take(6000).collect();
    format!("```json\n{cut}{}\n```\n", if cut.len() < text.len() { "\n… (cut at 6,000 characters)" } else { "" })
}

/// What goes into the report, gathered by the server.
pub struct Parts<'a> {
    pub model: &'a str,
    pub summary: &'a str,
    pub title: Option<&'a str>,
    pub call: Option<Value>,
    pub doc: &'a Value,
    pub include_elements: bool,
    pub values: Option<Value>,
    pub log: Option<Value>,
}

/// The report: {title, body (Markdown), file, contains, note}, written to FOLDER/reports/ when
/// the server has a models folder.
pub fn build(p: Parts, folder: Option<&std::path::Path>) -> Value {
    let title = p.title.map(String::from).unwrap_or_else(|| {
        let first: String = p.summary.lines().next().unwrap_or("").chars().take(90).collect();
        match p.call.as_ref().and_then(|c| c["tool"].as_str()) {
            Some(t) => format!("{t}: {first}"),
            None => first,
        }
    });
    let mut b = String::new();
    b.push_str(&format!("## What happened\n\n{}\n\n", p.summary.trim()));
    b.push_str(&format!("## Version\n\n- {}\n- {} {}\n\n", crate::about::version_line(), std::env::consts::OS, std::env::consts::ARCH));
    match &p.call {
        Some(c) => {
            b.push_str(&format!("## The call\n\n`{}`{}\n\n", c["tool"].as_str().unwrap_or("?"), c["at"].as_str().map_or(String::new(), |t| format!(" at {t}"))));
            b.push_str(&block(&c["arguments"]));
            if !c["answer"].is_null() {
                b.push_str("\nniisa answered:\n\n");
                b.push_str(&block(&c["answer"]));
            }
            b.push('\n');
        }
        None => b.push_str("## The call\n\nNo call is named.\n\n"),
    }
    if let Some(v) = &p.values {
        b.push_str("## The cells it touched\n\n");
        b.push_str(&block(v));
        b.push('\n');
    }
    b.push_str(&format!("## The model's shape\n\nModel `{}`{}.\n\n", p.model,
                        if p.include_elements { ", with every element" } else { ": element names only where the call named them" }));
    b.push_str(&shape(p.doc, p.include_elements));
    let log_lines = p.log.as_ref().and_then(|l| l["events"].as_array()).map_or(0, Vec::len);
    if log_lines > 0 {
        b.push_str("\n## The server's latest warnings and errors\n\n");
        b.push_str(&block(&p.log.as_ref().unwrap()["events"]));
    }
    b.push_str("\n---\nMade by niisa's report_issue. It sends nothing: read it, remove what should not be shared, then file it.\n");
    let mut out = json!({"title": title, "body": b,
                         "contains": {"element_names": if p.include_elements { "every element" } else { "only those the call named" },
                                      "rules": true, "cell_values": p.values.is_some(), "log_events": log_lines},
                         "note": "Nothing was sent. Read it and remove anything that should not be shared, then file it at https://github.com/niisa-io/niisa/issues/new (or give it to whoever runs niisa)."});
    if let Some(folder) = folder {
        let slug: String = p.model.chars().map(|c| if c.is_ascii_alphanumeric() { c.to_ascii_lowercase() } else { '-' }).collect();
        let stamp = crate::log::now_iso().replace([':', '.'], "-");
        let path = folder.join("reports").join(format!("{stamp}-{slug}.md"));
        match crate::access::write_private(&path, &format!("# {title}\n\n{b}")) {
            Ok(()) => out["file"] = json!(path.display().to_string()),
            Err(e) => out["file_problem"] = json!(e),
        }
    }
    out
}

/// The cells a call named (cell, or cells as {dimension: element} or {cell, value}), at most 50.
pub fn cells_of(args: &Value) -> Vec<Value> {
    let mut out = Vec::new();
    if args["cell"].is_object() {
        out.push(args["cell"].clone());
    }
    for c in args["cells"].as_array().into_iter().flatten().take(50) {
        if c["cell"].is_object() {
            out.push(c["cell"].clone());
        } else if c.is_object() {
            out.push(c.clone());
        }
    }
    out.truncate(50);
    out
}

