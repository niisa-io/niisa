// SPDX-License-Identifier: AGPL-3.0-only
//! The export tool (api.py export): a cube's cells, a dimension's elements, its attribute values or
//! a cube's rules from the committed model, as CSV text, or as a file in the import folder.

use crate::api::{api_err, Api, Res};
use crate::key::Key;
use crate::meta::normalise;
use serde_json::{json, Map, Value};

/// Rows an export returns as text; more go to a file (api.py EXPORT_INLINE).
const INLINE: usize = 10_000;

fn field(f: &str) -> String {
    if f.contains([',', '"', '\n', '\r']) {
        format!("\"{}\"", f.replace('"', "\"\""))
    } else {
        f.to_string()
    }
}

impl<K: Key> Api<K> {
    pub fn export(&self, args: &Map<String, Value>) -> Res<Value> {
        let arg = |k: &str| args.get(k).filter(|v| !v.is_null());
        let whats = ["cube", "dimension", "attributes", "rules"].map(String::from).to_vec();
        let what = arg("what").and_then(|v| v.as_str()).filter(|w| whats.iter().any(|x| x == w));
        let Some(what) = what else {
            return Err(api_err(format!("Cannot export {}.", crate::write::py_repr(arg("what").unwrap_or(&Value::Null))), whats,
                               "Export a cube, a dimension, a dimension's attributes or a cube's rules."));
        };
        let name = arg("name").and_then(|v| v.as_str()).filter(|s| !s.trim().is_empty());
        let Some(name) = name else {
            return Err(api_err(format!("Name the {} to export.", if matches!(what, "dimension" | "attributes") { "dimension" } else { "cube" }),
                               vec!["name".into()], r#"Pass name, for example {"what": "cube", "name": "Sales"}."#));
        };
        let rule_values = match arg("rule_values") {
            None => false,
            Some(Value::Bool(b)) => *b,
            Some(other) => return Err(api_err(format!("rule_values must be true or false, not {}.", crate::write::py_repr(other)),
                                              vec!["rule_values".into()], "Pass rule_values: true to include rule results.")),
        };
        if rule_values && what != "cube" {
            return Err(api_err("rule_values goes with a cube export.", vec!["rule_values".into()], "Leave it out, or export a cube."));
        }
        let file = match arg("file") {
            None => None,
            Some(Value::String(f)) if crate::load_data::safe_name(f) && !f.contains('/') && (f.to_lowercase().ends_with(".csv") || f.to_lowercase().ends_with(".txt")) => Some(f.clone()),
            Some(other) => return Err(api_err(format!("{} cannot name an export file.", crate::write::py_repr(other)), vec!["file".into()],
                                              r#"Give a file name ending in .csv (rules: .txt), such as "sales.csv"."#)),
        };
        let meta = self.base_meta();
        // A cube's cells are written one row at a time, to the file or to text, never as a table
        // (Dec 6: a 100M-cell export held ~23 GB and the server died).
        let cube = match what {
            "rules" | "dimension" => None,
            _ => Some(if what == "attributes" {
                let di = self.dimension_index(&json!(name))?;
                let target = format!("#_{}", meta.dimensions[di].name);
                meta.cubes.iter().position(|x| normalise(&x.name) == normalise(&target)).ok_or_else(|| {
                    api_err(format!("Dimension '{}' has no attributes.", meta.dimensions[di].name), vec![], "Declare one with add_attribute first.")
                })?
            } else {
                self.cube(&json!(name))?
            }),
        };
        let folder = match &file {
            Some(_) => Some(self.import_folder().ok_or_else(|| {
                api_err("This server has no import folder, so it cannot write files.", vec![], "Leave file out to get the export as text.")
            })?),
            None => None,
        };
        let (text, rows) = match (what, cube) {
            ("rules", _) => {
                let c = self.cube(&json!(name))?;
                let rules = &meta.cubes[c].rules;
                (if rules.is_empty() { String::new() } else { rules.join("\n\n") + "\n" }, rules.len())
            }
            ("dimension", _) => {
                let di = self.dimension_index(&json!(name))?;
                let d = &meta.dimensions[di];
                let ty = |e: &crate::meta::ElemMeta| e.ntype.clone().unwrap_or_else(|| if e.children.is_empty() { "numeric".into() } else { "total".into() });
                let live = |e: &crate::meta::ElemMeta| !e.deleted;
                let has_parent: std::collections::HashSet<u32> = d.elements.iter().filter(|e| live(e)).flat_map(|e| e.children.iter().map(|c| c.0)).collect();
                let mut table: Vec<Vec<String>> = Vec::new();
                let weight = |w| crate::meta::weight_json(w).to_string().trim_matches('"').to_string();
                let limited = crate::rights::limited(d);
                if limited {
                    // Security step 1c: readable elements, each under its nearest readable ancestors.
                    for (i, el) in d.elements.iter().enumerate().filter(|(i, e)| live(e) && crate::rights::sees(d, *i as u32)) {
                        let ups = crate::rights::seen_parents(d, i as u32);
                        if ups.is_empty() {
                            table.push(vec![el.name.clone(), String::new(), String::new(), ty(el)]);
                        }
                        for (p, w) in ups {
                            table.push(vec![el.name.clone(), d.elements[p as usize].name.clone(), weight(w), ty(el)]);
                        }
                    }
                }
                for (i, el) in d.elements.iter().enumerate().filter(|(_, e)| live(e) && !limited) {
                    if !has_parent.contains(&(i as u32)) {
                        table.push(vec![el.name.clone(), String::new(), String::new(), ty(el)]);
                    }
                    for &(c, w) in &el.children {
                        let ch = &d.elements[c as usize];
                        table.push(vec![ch.name.clone(), el.name.clone(), crate::meta::weight_json(w).to_string().trim_matches('"').to_string(), ty(ch)]);
                    }
                }
                let header = ["element", "parent", "weight", "type"].map(String::from).to_vec();
                (csv(&header, &table), table.len())
            }
            (_, Some(c)) => match (&file, &folder) {
                (Some(file), Some(folder)) => {
                    let part = folder.join(format!(".{file}.part"));
                    let written = std::fs::create_dir_all(folder)
                        .and_then(|_| std::fs::File::create(&part))
                        .and_then(|f| {
                            let mut w = std::io::BufWriter::with_capacity(1 << 20, f);
                            let rows = self.write_cube(&meta, c, rule_values, &mut w, None)?;
                            std::io::Write::flush(&mut w)?;
                            Ok(rows)
                        })
                        .and_then(|rows| std::fs::rename(&part, folder.join(file)).map(|_| rows));
                    match written {
                        Ok(rows) => (String::new(), rows),
                        Err(e) => {
                            let _ = std::fs::remove_file(&part);
                            return Err(api_err(format!("Could not write {file}: {e}"), vec![], "Check the import folder."));
                        }
                    }
                }
                _ => {
                    let mut buf: Vec<u8> = Vec::new();
                    let rows = self.write_cube(&meta, c, rule_values, &mut buf, Some(INLINE)).map_err(|e| api_err(e.to_string(), vec![], "Try again."))?;
                    (String::from_utf8(buf).unwrap_or_default(), rows)
                }
            },
            _ => unreachable!(),
        };
        if file.is_none() && rows > INLINE {
            return Err(api_err(format!("The export has {rows} rows; at most {INLINE} come back as text."), vec!["file".into()],
                               "Pass file (a name such as \"export.csv\") to write it to the import folder instead."));
        }
        let mut out = Map::new();
        out.insert("context".into(), self.context(None, None)?);
        out.insert("what".into(), json!(what));
        out.insert("name".into(), json!(name));
        out.insert("rows".into(), json!(rows));
        let (Some(file), Some(folder)) = (file, folder) else {
            out.insert("content".into(), json!(text));
            return Ok(Value::Object(out));
        };
        if cube.is_none() {
            std::fs::create_dir_all(&folder).and_then(|_| std::fs::write(folder.join(&file), text))
                .map_err(|e| api_err(format!("Could not write {file}: {e}"), vec![], "Check the import folder."))?;
        }
        out.insert("file".into(), json!(file));
        out.insert("note".into(), json!("Written to the import folder: load_data or load_dimension can read it by this name."));
        Ok(Value::Object(out))
    }
    /// A cube's export, written row by row to `w`: the header, then each input (with
    /// rule_values, each stored cell's value) and text cell in coordinate order. The cells are
    /// read as packed keys and named one row at a time. With `limit`, rows past it are counted,
    /// not written. Returns the rows.
    fn write_cube(&self, meta: &crate::meta::Meta, c: usize, rule_values: bool, w: &mut dyn std::io::Write, limit: Option<usize>) -> std::io::Result<usize> {
        let cm = &meta.cubes[c];
        let order = cm.shown_positions(); // columns in the cube's order (restructure_cube)
        let header: Vec<String> = cm.shown_dims().iter().map(|&d| meta.dimensions[d].name.clone()).chain(["value".to_string()]).collect();
        write_row(w, header.iter().map(|s| s.as_str()))?;
        let model = self.model();
        let ruled = !rule_values && !model.cubes[c].rules.is_empty();
        let old_check = std::env::var("NIISA_TEST_STET_HIDDEN").is_ok(); // tests: see shown_inputs
        let shown = |k: &[u32], v: i64| -> bool {
            if !ruled {
                return true;
            }
            match model.winning(c, k, true) {
                None => true,
                Some(ri) => !old_check && v != 0 && self.engine.stets(None, c, ri, k, true), // inputs where a rule stets too (4b.2c)
            }
        };
        let mut cells = self.engine.base_cells_sorted_iter(c).peekable(); // a batch at a time (item 5)
        let mut texts: Vec<Vec<u32>> = self.text.cells(None, c).into_iter().map(|(k, _)| k).collect();
        texts.sort();
        texts.dedup();
        let n = cm.dims.len();
        let rights = crate::rights::cube_rights(&cm.name, &cm.dims.iter().map(|&d| &meta.dimensions[d]).collect::<Vec<_>>());
        let mut k = vec![0u32; n];
        let (mut t, mut rows) = (0usize, 0usize);
        loop {
            let num = loop {
                let Some(&(key, v)) = cells.peek() else { break None };
                self.engine.unpack_key(c, key, &mut k);
                if shown(&k, v) {
                    break Some(k.clone());
                }
                cells.next();
            };
            let coord = match (num, texts.get(t)) {
                (None, None) => break,
                (Some(a), Some(b)) if *b < a => { t += 1; b.clone() }
                (Some(a), Some(b)) if *b == a => { t += 1; cells.next(); a }
                (Some(a), _) => { cells.next(); a }
                (None, Some(b)) => { t += 1; b.clone() }
            };
            // A cell under a deleted element cannot be read or loaded back: never exported (a
            // rule filled such cells before Dec 21, and stored files may still hold them).
            if coord.iter().enumerate().any(|(p, &e)| meta.dimensions[cm.dims[p]].elements[e as usize].deleted) {
                continue;
            }
            // Security step 2: a cell the caller may not read.
            if rights.as_ref().is_some_and(|r| r.level(&coord) == 0) {
                continue;
            }
            let Some(v) = self.value(None, c, &coord) else { continue };
            rows += 1;
            if limit.is_some_and(|l| rows > l) {
                continue;
            }
            let value = match crate::api::out(Some(v)) { Value::String(s) => s, other => other.to_string() };
            let names = order.iter().map(|&p| meta.dimensions[cm.dims[p]].elements[coord[p] as usize].name.as_str());
            write_row(w, names.chain(std::iter::once(value.as_str())))?;
        }
        Ok(rows)
    }
}

fn write_row<'a>(w: &mut dyn std::io::Write, fields: impl Iterator<Item = &'a str>) -> std::io::Result<()> {
    for (i, f) in fields.enumerate() {
        if i > 0 {
            w.write_all(b",")?;
        }
        w.write_all(field(f).as_bytes())?;
    }
    w.write_all(b"\n")
}

fn csv(header: &[String], table: &[Vec<String>]) -> String {
    std::iter::once(header).chain(table.iter().map(|r| r.as_slice()))
        .map(|r| r.iter().map(|f| field(f)).collect::<Vec<_>>().join(",") + "\n").collect()
}
