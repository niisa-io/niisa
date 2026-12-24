// SPDX-License-Identifier: AGPL-3.0-only
//! The model as a model directory again, and a new empty model (stage plan 8a.2).
//!
//!   niisa model ENGINE_DIR --out MODEL_DIR [--force]   the current document and every cube's inputs
//!   niisa init DIR [--name NAME]                        an empty format 1 model, compiled
//!
//! `niisa model` writes what the engine directory holds now: the document it was compiled from
//! (source.json) with the committed structure changes applied (saved subsets, as given), and
//! every cube's input cells, commits still in the log included, as data files in load's format
//! (`data/<Cube>.csv`; a dimension's attribute values as `data/<Dimension>.attributes.csv`, and
//! taken out of the document so a later compile reads them from one place). Compiling the result
//! gives the same cells.

use serde_json::{json, Map, Value};
use std::path::Path;

fn err(kind: &str, problem: impl Into<String>, suggestion: &str) -> Value {
    json!({"error": kind, "problem": problem.into(), "valid_options": [], "suggestion": suggestion})
}

fn io(e: impl std::fmt::Display) -> Value {
    json!({"error": "IOError", "problem": e.to_string()})
}


/// Take declared attributes' values out of the document's elements (they go to the attributes file).
pub fn strip_attribute_values(doc: &mut Value) {
    for dim in doc["dimensions"].as_array_mut().into_iter().flatten() {
        let declared = dim.get("attributes").and_then(|a| a.as_object()).is_some_and(|a| !a.is_empty());
        if !declared {
            continue;
        }
        if let Some(elements) = dim.get_mut("elements").and_then(|e| e.as_object_mut()) {
            for meta in elements.values_mut() {
                if let Some(m) = meta.as_object_mut() {
                    m.remove("attributes");
                }
            }
        }
    }
}

pub fn write_model(engine_dir: &Path, out: &Path, force: bool) -> Result<Value, Value> {
    let start = std::time::Instant::now();
    if !force && (out.join("model.json").exists() || out.join("data").exists()) {
        return Err(err("DataError", format!("{} already holds a model (model.json or data/)", out.display()),
                       "Write to a new directory, or pass --force to replace model.json and the data files of every cube."));
    }
    let source = engine_dir.join("source.json");
    if !source.exists() {
        return Err(err("DataError", format!("{}: no such file", source.display()),
            "This engine directory was compiled before niisa kept the model document; compile its model again with niisa compile."));
    }
    let source = crate::integrity::read_json(&source).map_err(io)?;
    let recovered = crate::persist::recover(engine_dir).map_err(|e| err("DataError", e, "Compile the model into the directory again, then retry."))?;
    let model = crate::persist::load_model(engine_dir).map_err(io)?;
    // Every committed structure operation (subsets, rules, labels) not yet in source.json.
    let from = crate::persist::structure_from(engine_dir);
    let applied: Vec<&Value> = recovered.doc.structure.iter().filter(|i| i[0]["version"].as_u64().unwrap_or(0) > from).collect();
    let subsets = applied.iter().filter(|i| crate::structure::is_subset_op(&i[0])).count();
    let mut doc = crate::persist::current_document(&source, &recovered.doc.structure, from);
    let (changes, text_changes) = crate::persist::overrides(engine_dir, &model, &recovered.records).map_err(io)?;
    std::fs::create_dir_all(out.join("data")).map_err(io)?;
    let mut cubes = Vec::new();
    for (ci, cube) in model.cubes.iter().enumerate() {
        // Every cell an input can be: leaves, and in an attribute cube every element.
        let keep: Vec<Vec<bool>> = (0..model.ndims(ci))
            .map(|p| if cube.attribute { vec![true; model.dim(ci, p).n()] } else { model.dim(ci, p).is_leaf.clone() })
            .collect();
        let mut cells: std::collections::BTreeMap<Vec<u32>, i64> = crate::load::stored_cells(engine_dir, &model, ci, &keep).map_err(io)?.into_iter().collect();
        for (c, v) in &changes[ci] {
            if *v == 0 {
                cells.remove(c);
            } else {
                cells.insert(c.clone(), *v);
            }
        }
        let texts = crate::load::stored_text(engine_dir, &model, ci, &keep, &text_changes[ci]).map_err(io)?;
        let cells: Vec<(Vec<u32>, i64)> = cells.into_iter().collect();
        let path = if cube.attribute {
            out.join("data").join(format!("{}.attributes.csv", model.dims[cube.dims[0]].name))
        } else {
            out.join("data").join(format!("{}.csv", cube.name))
        };
        let n = crate::load::write_csv(&path, &model, ci, &cells, &texts, false, &|_| true).map_err(io)?;
        if cube.attribute {
            // The attributes file names its columns element, attribute, value.
            let body = std::fs::read_to_string(&path).map_err(io)?;
            let rest = body.split_once('\n').map_or("", |(_, r)| r);
            std::fs::write(&path, format!("element,attribute,value\n{rest}")).map_err(io)?;
        }
        let parquet = out.join("data").join(format!("{}.parquet", cube.name));
        if parquet.exists() {
            std::fs::remove_file(&parquet).map_err(io)?; // compile prefers Parquet; this CSV is the current data
        }
        cubes.push(json!({"cube": cube.name, "file": format!("data/{}", path.file_name().unwrap().to_string_lossy()), "cells": n}));
    }
    strip_attribute_values(&mut doc);
    std::fs::write(out.join("model.json"), serde_json::to_string_pretty(&doc).unwrap() + "\n").map_err(io)?;
    Ok(json!({"model_dir": out.display().to_string(), "version": recovered.records.iter().filter_map(|r| r["v"].as_u64()).fold(recovered.doc.version, u64::max),
              "subsets_applied": subsets, "structure_applied": applied.len(), "cubes": cubes, "seconds": start.elapsed().as_secs_f64()}))
}

pub fn init(dir: &Path, name: Option<&str>) -> Result<Value, Value> {
    let name = name.map(String::from).unwrap_or_else(|| dir.file_name().map_or("model".into(), |n| n.to_string_lossy().to_string()));
    init_with(dir, &name, None)
}

/// An empty model named `name` (with a description) in `dir`, compiled (create_model, 8a.6b).
pub fn init_with(dir: &Path, name: &str, description: Option<&str>) -> Result<Value, Value> {
    if dir.join("model.json").exists() {
        return Err(err("DataError", format!("{} already holds a model (model.json)", dir.display()),
                       "Choose a new directory, or compile the model that is there with niisa compile."));
    }
    let mut doc = Map::new();
    doc.insert("format".into(), json!(1));
    doc.insert("name".into(), json!(name));
    if let Some(d) = description {
        doc.insert("description".into(), json!(d));
    }
    doc.insert("dimensions".into(), json!([]));
    doc.insert("cubes".into(), json!([]));
    std::fs::create_dir_all(dir).map_err(io)?;
    std::fs::write(dir.join("model.json"), serde_json::to_string_pretty(&Value::Object(doc)).unwrap() + "\n").map_err(io)?;
    let report = crate::compile::compile_dir(dir, None, false)?;
    Ok(json!({"model_dir": dir.display().to_string(), "engine_dir": report["out"], "next": format!("niisa serve {}", dir.join("engine").display())}))
}
