// SPDX-License-Identifier: AGPL-3.0-only
//! load_data (stage plan 8a.6): input cells from files in the import folder, checked row by row
//! (load.rs) and committed in one step, as api.py load_data does.
//!
//! The import folder is NIISA_IMPORT_DIR, or `import` beside the engine directory. Names are
//! relative to it; nothing outside it can be read. mode 'set' gives each cell the file's value
//! (the last row for a cell wins); 'add' adds the rows to what is there. `clear` empties a
//! slice's input cells first. Any refused row loads nothing unless skip_refused; dry_run reports
//! without loading.

use crate::api::{api_err, as_str, truthy, Api, CellKey, In, Ordered, Res, V};
use crate::dec::Dec;
use crate::key::Key;
use crate::load::{Cell, Checked, Checker, Refused, SHOW};
use crate::write::{data_err_with, internal, op_key, py_repr, same_value, v_dec};
use rayon::prelude::*;
use serde_json::{json, Map, Value};
use std::path::{Path, PathBuf};

const LOAD_MODES: [&str; 2] = ["set", "add"];
const EMPTY_FOLDER: &str = "(the import folder is empty)";

/// What an agent may name: data files and folders directly in the import folder (loading.py listing).
fn listing(folder: &Path) -> Vec<String> {
    let Ok(read) = std::fs::read_dir(folder) else { return Vec::new() };
    let mut entries: Vec<(String, PathBuf)> = read.filter_map(|e| e.ok()).map(|e| (e.file_name().to_string_lossy().into_owned(), e.path())).collect();
    entries.sort();
    let mut names = Vec::new();
    for (name, path) in entries {
        if path.is_dir() {
            names.push(format!("{name}/"));
        } else if is_data(&path) {
            names.push(name);
        }
    }
    names
}

fn is_data(path: &Path) -> bool {
    path.extension().is_some_and(|e| crate::load::DATA_SUFFIXES.iter().any(|s| e.eq_ignore_ascii_case(s)))
}

/// A load planned (`load_plan`): done already (a replay or a dry run), or ready to commit.
pub enum LoadStep {
    Done(Value),
    Ready(Box<LoadPlan>),
}

/// What `load_publish` needs from planning.
pub struct LoadPlan {
    entries: Vec<(CellKey, Option<V>, Option<In>)>,
    cubes: Vec<usize>,
    result: Map<String, Value>,
    single: bool,
    op_id: Value,
    n_rows: usize,
    phases: Vec<(&'static str, f64)>,
    t0: std::time::Instant,
    rss0: u64,
}

/// The data files a folder name stands for, in name order (not recursive).
fn files_in(folder: &Path, name: &str) -> Vec<(String, PathBuf)> {
    let Ok(read) = std::fs::read_dir(folder) else { return Vec::new() };
    let mut entries: Vec<(String, PathBuf)> = read.filter_map(|e| e.ok()).map(|e| (e.file_name().to_string_lossy().into_owned(), e.path())).collect();
    entries.sort();
    entries
        .into_iter()
        .filter(|(_, p)| p.is_file() && is_data(p))
        .map(|(n, p)| (format!("{}/{n}", name.trim_end_matches('/')), p))
        .collect()
}

/// A name inside the import folder: relative, with no '..' part.
pub(crate) fn safe_name(name: &str) -> bool {
    let b = name.as_bytes();
    if name.is_empty() || name.starts_with(['/', '\\']) || name.contains('\\') || (b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':') {
        return false;
    }
    !name.split('/').any(|part| part == "..")
}

pub(crate) fn inside(folder: &Path, path: &Path) -> bool {
    match (folder.canonicalize(), path.canonicalize()) {
        (Ok(f), Ok(p)) => p.starts_with(f),
        _ => false,
    }
}

/// A number at `scale` decimals as decimal text.
pub(crate) fn scaled_text(v: i128, scale: u32) -> String {
    let neg = v < 0;
    let digits = v.unsigned_abs().to_string();
    let s = scale as usize;
    let body = if s == 0 {
        digits
    } else if digits.len() > s {
        format!("{}.{}", &digits[..digits.len() - s], &digits[digits.len() - s..])
    } else {
        format!("0.{}{digits}", "0".repeat(s - digits.len()))
    };
    if neg { format!("-{body}") } else { body }
}

/// One cube's part of a load: what api.py load_data's `items` hold.
struct Item {
    cube: Value,
    file: Option<Value>,
    mode: Value,
    clear: Option<Value>,
}

/// Refused rows by reason, with up to SHOW of each (file, row, fields).
/// One load item's rows, compact (item 5, Dec 13): each number cell's coordinate (`nd` a cell)
/// and value; text cells and refused rows as checked.
/// Rows from which a load is planned on every core (par_plan); NIISA_PAR_PLAN_MIN sets it (tests).
fn par_plan_min() -> usize {
    std::env::var("NIISA_PAR_PLAN_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(100_000)
}

/// NIISA_SERIAL_PLAN=1: every load planned one row at a time, as before Dec 26.
fn serial_plan() -> bool {
    std::env::var("NIISA_SERIAL_PLAN").is_ok_and(|v| v == "1")
}

/// NIISA_CHECK_PAR_PLAN=1: a load planned on every core is planned one row at a time too, and
/// the two must be the same cells in the same order with the same values (tests).
fn check_par_plan() -> bool {
    std::env::var("NIISA_CHECK_PAR_PLAN").is_ok_and(|v| v == "1")
}

/// A set-mode load's number rows planned as `Ordered::insert` one row at a time plans them: each
/// cell once, at its first row's place, holding its last row's value (0 clears). The rows are
/// sorted by coordinate on every core to find a cell's rows, then each cell is built on any core.
fn par_plan(model: &crate::model::Model, c: usize, nd: usize, coords: &[u32], vals: &[i128]) -> Vec<(CellKey, Option<In>)> {
    let n = vals.len();
    let coord = |i: usize| &coords[i * nd..(i + 1) * nd];
    let mut idx: Vec<u32> = (0..n as u32).collect();
    idx.par_sort_unstable_by(|&a, &b| coord(a as usize).cmp(coord(b as usize)).then(a.cmp(&b)));
    // For a cell's first row, its last row; u32::MAX for every other row.
    let mut last_of = vec![u32::MAX; n];
    let mut i = 0;
    while i < n {
        let mut j = i;
        while j + 1 < n && coord(idx[j + 1] as usize) == coord(idx[i] as usize) {
            j += 1;
        }
        last_of[idx[i] as usize] = idx[j];
        i = j + 1;
    }
    drop(idx);
    (0..n)
        .into_par_iter()
        .filter(|&i| last_of[i] != u32::MAX)
        .map(|i| {
            let k = coord(i).to_vec();
            let scale = model.cell_type(c, &k).scale;
            let v = vals[last_of[i] as usize];
            ((c, k), if v == 0 { None } else { Some(In::Num(Dec::scaled(v, scale))) })
        })
        .collect()
}

#[derive(Default)]
struct ItemRows {
    nd: usize,
    coords: Vec<u32>,
    vals: Vec<i128>,
    other: Vec<(std::sync::Arc<str>, Checked)>,
    /// Rows read, and those rounded and kept.
    n: usize,
    rounded: usize,
}

impl ItemRows {
    fn add(&mut self, file: &std::sync::Arc<str>, r: Checked) {
        self.n += 1;
        if r.rounded && r.res.is_ok() {
            self.rounded += 1;
        }
        match &r.res {
            Ok(Cell::Num(k, v)) => {
                self.coords.extend_from_slice(&k[..self.nd]);
                self.vals.push(*v);
            }
            _ => self.other.push((file.clone(), r)),
        }
    }
}

/// A planned row: a number cell (coordinate, value) or a text cell.
enum Either<'a> {
    Num((&'a [u32], &'a i128)),
    Text((&'a [u32; crate::model::MAXD], &'a Option<String>)),
}

fn refused_by_reason<'a, S: AsRef<str> + 'a>(rows: impl Iterator<Item = &'a (S, Checked)>) -> (Map<String, Value>, usize) {
    let mut refused: Map<String, Value> = Map::new();
    let mut n = 0usize;
    for (file, r) in rows {
        if let Err(why) = &r.res {
            n += 1;
            let entry = refused.entry(why.reason()).or_insert_with(|| json!({"rows": 0, "first": []}));
            entry["rows"] = json!(entry["rows"].as_u64().unwrap() + 1);
            let first = entry["first"].as_array_mut().unwrap();
            if first.len() < SHOW {
                first.push(json!({"file": file.as_ref(), "row": r.row, "values": r.shown}));
            }
        }
    }
    (refused, n)
}

impl<K: Key> Api<K> {
    pub fn load_data(&mut self, args: &Map<String, Value>) -> Res<Value> {
        // Planned beside readers when this call was prepared (docs/concurrency.md, step B), with
        // no writer in between, so the plan is the one planning now would make.
        let step = match self.prepared.get_mut().unwrap_or_else(|p| p.into_inner()).take() {
            Some((given, step)) if &given == args => step,
            _ => self.load_plan(args),
        };
        match step? {
            LoadStep::Done(v) => Ok(v),
            LoadStep::Ready(plan) => self.load_publish(*plan),
        }
    }

    /// Plan this load beside readers (step B): the result for `load_data` to take.
    pub fn prepare_load(&self, args: &Map<String, Value>) {
        let step = self.load_plan(args);
        *self.prepared.lock().unwrap_or_else(|p| p.into_inner()) = Some((args.clone(), step));
    }

    /// Everything a load does before the base changes: the files read and checked, each changed
    /// cell's old and new value, and the answer so far. Reads only, so it runs beside readers.
    fn load_plan(&self, args: &Map<String, Value>) -> Res<LoadStep> {
        let loads = args.get("loads").filter(|l| !l.is_null());
        if loads.is_none() && !truthy(args.get("cube")) {
            return Err(api_err("load_data needs a cube.", self.seen_cube_names(), "Name the cube to load into."));
        }
        let given = |k: &str| args.get(k).is_some_and(|v| !v.is_null());
        if loads.is_some() && (truthy(args.get("cube")) || given("file") || args.get("mode").is_some_and(|m| m != "set") || given("clear")) {
            return Err(api_err("Give either loads, or cube and file, not both.", vec!["loads".into(), "cube".into(), "file".into()],
                               "With loads, give each cube's file, mode and clear inside its entry."));
        }
        let op_id = args.get("op_id").cloned().unwrap_or(Value::Null);
        if truthy(Some(&op_id)) {
            if let Some(done) = self.direct_ops.get(&op_key(&op_id)) {
                let mut r = done.as_object().unwrap().clone();
                r.insert("replayed".into(), json!(true));
                return Ok(LoadStep::Done(Value::Object(r)));
            }
        }
        let items = match loads {
            None => vec![Item {
                cube: args["cube"].clone(),
                file: args.get("file").cloned(),
                mode: args.get("mode").cloned().unwrap_or(json!("set")),
                clear: args.get("clear").filter(|c| !c.is_null()).cloned(),
            }],
            Some(l) => self.load_items(l)?,
        };
        let mut cubes: Vec<usize> = Vec::new();
        for item in &items {
            if !item.mode.as_str().is_some_and(|m| LOAD_MODES.contains(&m)) {
                return Err(api_err(
                    format!("Unknown mode {}.", py_repr(&item.mode)),
                    LOAD_MODES.iter().map(|m| m.to_string()).collect(),
                    "Use 'set' to give each cell the file's value, or 'add' to add the file's values to what is there.",
                ));
            }
            let c = self.cube(&item.cube)?;
            if self.meta.cubes[c].of.is_some() {
                return Err(api_err(format!("Cube '{}' holds attribute values, which load_data does not load.", self.meta.cubes[c].name),
                                   vec!["load_dimension".into(), "write_cells".into()],
                                   "Load attribute values with load_dimension: a file with an element column and one column per attribute sets the values of the elements it names (they stay where they are). write_cells suits a few values."));
            }
            if cubes.contains(&c) {
                return Err(api_err(format!("Cube '{}' is in loads twice.", self.meta.cubes[c].name),
                                   cubes.iter().map(|&x| self.meta.cubes[x].name.clone()).collect(),
                                   "Give each cube one entry; its file may be a list of files or a folder."));
            }
            cubes.push(c);
        }
        let round = truthy(args.get("round"));
        let (dry_run, skip_refused) = (truthy(args.get("dry_run")), truthy(args.get("skip_refused")));
        let comma = match args.get("decimal").filter(|d| !d.is_null()) {
            None => self.meta.settings.decimal == ',',
            Some(d) => match d.as_str() {
                Some(".") => false,
                Some(",") => true,
                _ => return Err(api_err(format!("Unknown decimal {}.", py_repr(d)), vec![".".into(), ",".into()],
                                        "Use \",\" for files that write 1.234,56 (points then group thousands), or \".\" for 1234.56.")),
            },
        };
        let files: Vec<Vec<(String, PathBuf)>> = items.iter().map(|item| self.import_files(item.file.as_ref())).collect::<Res<_>>()?;
        let rows_estimate: u64 = files.iter().flatten().map(|(_, p)| crate::load::estimate_rows(p)).sum();
        let named: Vec<&str> = files.iter().flatten().map(|(n, _)| n.as_str()).collect();
        // Item 5 (Dec 13): pages the allocator kept after earlier work go back first, so
        // admission counts what is held: 2.2 GB on the billion-cell test, where six 5M-row loads
        // took a 960M-cell server from 14.2 to 16.4 GB resident and the next load was refused.
        crate::memory::release_freed();
        if let Some(problem) = crate::load::admit(rows_estimate, &format!("'{}'", named.join("', '"))) {
            return Err(data_err_with(problem, vec!["file".into()],
                "Load the rows in parts: split the file and load the parts in separate calls (a folder loads in one call, so it needs the memory of all its files). Or restart the server with a higher NIISA_MEMORY_LIMIT."));
        }

        // Read and check every file.
        let t0 = std::time::Instant::now();
        let rss0 = crate::memory::resident_bytes();
        let mut phases: Vec<(&str, f64)> = Vec::new();
        let lap = |name: &'static str, phases: &mut Vec<(&str, f64)>| phases.push((name, t0.elapsed().as_secs_f64()));
        let model = self.model();
        // Item 5 (Dec 13): each file's rows are checked as they are read and kept compact: a
        // number cell's coordinate and value only; text cells and refused rows as checked
        // (every row's check, 160 bytes and more, was kept until planning).
        let mut rows: Vec<ItemRows> = Vec::new();
        for ((item, &c), its) in items.iter().zip(&cubes).zip(&files) {
            let checker = Checker::new(model, &self.meta, c, item.mode == "add", round, comma);
            let nd = self.meta.cubes[c].dims.len();
            let mut mine = ItemRows { nd, ..Default::default() };
            for (name, path) in its {
                let shared: std::sync::Arc<str> = name.as_str().into();
                checker.check_file_each(path, |r| mine.add(&shared, r)).map_err(|e| self.file_error(c, name, e))?;
            }
            rows.push(mine);
        }
        let (refused, n_refused) = refused_by_reason(rows.iter().flat_map(|m| m.other.iter()));
        let n_rows: usize = rows.iter().map(|r| r.n).sum();
        if n_refused > 0 && !skip_refused && !dry_run {
            let parts: Vec<String> = refused
                .iter()
                .map(|(reason, e)| {
                    let f = &e["first"][0];
                    let values: Vec<String> = f["values"].as_array().unwrap().iter().map(as_str).collect();
                    format!("{reason}: {} (first: {} row {}: {})", e["rows"], as_str(&f["file"]), f["row"], values.join(","))
                })
                .collect();
            let decimals = refused.contains_key(&Refused::Decimals.reason());
            let comma_like = rows.iter().flat_map(|m| m.other.iter()).find_map(|(_, r)| match &r.res {
                Err(Refused::NotNumberComma(v)) => Some(v.clone()),
                _ => None,
            });
            let mut options: Vec<String> = if decimals { vec!["round".into()] } else { vec![] };
            if comma_like.is_some() {
                options.push("decimal".into());
            }
            options.extend(["skip_refused".into(), "dry_run".into()]);
            let mut suggestion = String::new();
            if decimals {
                suggestion.push_str("Pass round: true to round values to the cells' decimals (half away from zero). ");
            }
            if let Some(v) = comma_like {
                suggestion.push_str(&format!("Values such as '{v}' look like decimal commas: pass decimal: \",\" (or set the model's decimal setting to \",\"). "));
            }
            suggestion.push_str("Fix the rows, or pass skip_refused: true to load the other rows; dry_run: true lists the refused rows by reason without loading.");
            return Err(data_err_with(
                format!("{n_refused} of {n_rows} rows were refused, so nothing was loaded: {}.", parts.join("; ")),
                options,
                suggestion,
            ));
        }
        lap("checked", &mut phases);

        // Each cube's cells to write: a cleared slice first, then the rows in file order. Each
        // changed cell's old value is read once, here, for the count, the history and the commit
        // (fix 3, Nov 28: it was read twice more, and add mode checked every sum through text).
        let mut entries: Vec<(CellKey, Option<V>, Option<In>)> = Vec::with_capacity(rows.iter().map(|m| m.n).sum());
        let mut reports: Vec<Map<String, Value>> = Vec::new();
        // Where planning's time goes (debug log, planning_phases): the rows, the sums, the old values.
        let (mut rows_s, mut sums_s, mut olds_s, mut value_s) = (0f64, 0f64, 0f64, 0f64);
        // Item 5 (Dec 13): each item's rows are dropped once planned and counted, and its planned
        // cells move into the entries: the rows, the planned cells and the entries were all held
        // at once (about 600 bytes a row; a 10M-row load peaked 5.5 GB above the server).
        for (((item, &c), its), mine) in items.iter().zip(&cubes).zip(&files).zip(std::mem::take(&mut rows)) {
            let add = item.mode == "add";
            let nd = self.meta.cubes[c].dims.len();
            let mut planned: Ordered<Option<In>> = Ordered::with_capacity(mine.n);
            // add mode: each cell's value before the load and the sum so far, at the cell's scale
            let mut sums: Ordered<(Option<V>, i128, u32)> = if add { Ordered::with_capacity(mine.n) } else { Ordered::default() };
            let mut cleared: std::collections::HashSet<Vec<u32>> = Default::default();
            if let Some(slice) = &item.clear {
                let cells = self.clear_cells(c, slice)?;
                // Security step 2b: clear empties only cells the caller may write.
                let unwritten = self.cube_rights_of(c).map_or(0, |r| cells.iter().filter(|k| r.level(k) < 2).count());
                if unwritten > 0 {
                    return Err(api_err(format!("You may not write {unwritten} of the cells clear would empty."), vec!["clear".into()], "Narrow clear to cells your roles may write, or ask a model admin to change the grants."));
                }
                for coord in cells {
                    cleared.insert(coord.clone());
                    planned.insert((c, coord), None);
                }
            }
            let t = std::time::Instant::now();
            // Dec 26 (0.2 item 2): a big load that only sets numbers is planned on every core, the
            // same cells in the same order (see par_plan); the rest one row at a time, below.
            let par = (!add && item.clear.is_none() && mine.vals.len() >= par_plan_min() && !serial_plan()
                && !mine.other.iter().any(|(_, r)| matches!(r.res, Ok(Cell::Text(..)))))
                .then(|| par_plan(self.model(), c, nd, &mine.coords, &mine.vals));
            // Number cells, then text cells: a cell is one or the other, so each keeps its file order.
            let texts = mine.other.iter().filter_map(|(_, r)| match &r.res {
                Ok(Cell::Text(k, t)) => Some((k, t)),
                _ => None,
            });
            let nums = mine.coords.chunks_exact(nd.max(1)).zip(&mine.vals).map(|(k, v)| (k, v));
            let check_par = par.is_some() && check_par_plan();
            let one_by_one = par.is_none() || check_par;
            for cell in nums.map(Either::Num).chain(texts.map(Either::Text)).filter(|_| one_by_one) {
                match cell {
                    Either::Num((k, v)) => {
                        let coord = k[..nd].to_vec();
                        let scale = self.model().cell_type(c, &coord).scale;
                        cleared.remove(&coord);
                        let key: CellKey = (c, coord);
                        if add {
                            if let Some(e) = sums.get_mut(&key) {
                                e.1 += *v;
                            } else {
                                let tv = std::time::Instant::now();
                                let old = self.value(None, c, &key.1);
                                value_s += tv.elapsed().as_secs_f64();
                                let start = if planned.get(&key).is_some() {
                                    0 // cleared by this load first
                                } else {
                                    match old {
                                        None => 0,
                                        Some(V::Fixed(n, s)) if s == scale => n,
                                        Some(other) => v_dec(other)?.quantize(scale).try_into().map_err(|_| internal("a value too large to add to"))?,
                                    }
                                };
                                sums.insert(key, (old, start + *v, scale));
                            }
                        } else {
                            // The row check (load.rs Checker) already refused totals, rule cells,
                            // floats, extra decimals and values too large, as check_input does: the
                            // value goes straight in at its scale, not through text and back.
                            planned.insert(key, if *v == 0 { None } else { Some(In::Num(Dec::scaled(*v, scale))) });
                        }
                    }
                    Either::Text((k, t)) => {
                        let coord = k[..nd].to_vec();
                        let v = match t {
                            Some(s) => self.check_value(c, &coord, &Value::String(s.clone()))?,
                            None => None,
                        };
                        cleared.remove(&coord);
                        planned.insert((c, coord), v);
                    }
                }
            }
            if check_par {
                let a: Vec<String> = planned.iter().map(|(k, v)| format!("{k:?}={v:?}")).collect();
                let b: Vec<String> = par.as_ref().unwrap().iter().map(|(k, v)| format!("{k:?}={v:?}")).collect();
                assert!(a == b, "NIISA_CHECK_PAR_PLAN: the parallel plan differs ({} cells against {})", b.len(), a.len());
                planned = Ordered::default();
            }
            rows_s += t.elapsed().as_secs_f64();
            let t = std::time::Instant::now();
            // A sum is checked as check_input checks a value: at most 18 digits at the store scale.
            for (k, (_, sum, scale)) in sums.iter() {
                let largest = (10i128.pow(18) - 1) / 10i128.pow(scale.max(&2) - scale);
                if sum.abs() > largest {
                    self.check_input(c, &k.1, Some(&scaled_text(*sum, *scale)))?; // its error
                }
                planned.insert(k.clone(), if *sum == 0 { None } else { Some(In::Num(Dec::scaled(*sum, *scale))) });
            }
            sums_s += t.elapsed().as_secs_f64();
            let (mine_refused, n) = refused_by_reason(mine.other.iter());
            let mut report = Map::new();
            report.insert("files".into(), json!(its.iter().map(|f| f.0.clone()).collect::<Vec<_>>()));
            report.insert("rows".into(), json!(mine.n));
            report.insert("loaded".into(), json!(mine.n - n));
            report.insert("refused".into(), json!(n));
            if !mine_refused.is_empty() {
                report.insert("refused_by_reason".into(), Value::Object(mine_refused));
            }
            if round {
                report.insert("rounded".into(), json!(mine.rounded));
            }
            drop(mine);
            let t = std::time::Instant::now();
            let before = entries.len();
            if let Some(par) = par {
                // Each cell's old value on every core (reads take no lock), kept in plan order.
                let olds: Vec<Option<V>> = par.par_iter().map(|(k, _)| self.value(None, c, &k.1)).collect();
                for ((k, new), old) in par.into_iter().zip(olds) {
                    if !same_value(old, new.as_ref()) {
                        entries.push((k, old, new));
                    }
                }
            }
            for (k, new) in planned.into_entries() {
                let old = match sums.get(&k) {
                    Some((old, ..)) => *old,
                    None => self.value(None, c, &k.1),
                };
                if !same_value(old, new.as_ref()) {
                    entries.push((k, old, new));
                }
            }
            olds_s += t.elapsed().as_secs_f64();
            if item.clear.is_some() {
                report.insert("cleared".into(), json!(cleared.len()));
            }
            report.insert("cells_changed".into(), json!(entries.len() - before));
            reports.push(report);
        }
        let t = std::time::Instant::now();
        drop(rows);
        let drop_s = t.elapsed().as_secs_f64();
        lap("planned", &mut phases);
        if n_rows >= 100_000 {
            crate::log::event(crate::log::Level::Debug, "planning_phases", json!({"rows_seconds": rows_s, "of_which_old_values_seconds": value_s, "sums_seconds": sums_s, "olds_seconds": olds_s, "drop_rows_seconds": drop_s}));
        }
        let changed: u64 = reports.iter().map(|r| r["cells_changed"].as_u64().unwrap()).sum();

        let single = loads.is_none();
        let mut result = Map::new();
        result.insert("context".into(), self.context(if single { Some(cubes[0]) } else { None }, None)?);
        result.insert("op_id".into(), op_id.clone());
        if single {
            let mut report = reports.pop().unwrap();
            report.remove("cells_changed");
            result.extend(report);
        } else {
            let listed: Vec<Value> = cubes.iter().zip(reports).map(|(&c, report)| {
                let mut m = Map::new();
                m.insert("cube".into(), json!(self.meta.cubes[c].name));
                m.extend(report);
                Value::Object(m)
            }).collect();
            result.insert("loads".into(), Value::Array(listed));
            result.insert("rows".into(), json!(n_rows));
            result.insert("loaded".into(), json!(n_rows - n_refused));
            result.insert("refused".into(), json!(n_refused));
        }
        if dry_run {
            result.insert("dry_run".into(), json!(true));
            result.insert("cells_changed".into(), json!(changed));
            let stop = if n_refused > 0 && !skip_refused {
                " As called, the refused rows would stop the load: fix them, or pass round or skip_refused."
            } else {
                ""
            };
            result.insert("note".into(), json!(format!("Nothing was loaded (dry_run).{stop} Call again without dry_run to load and commit.")));
            return Ok(LoadStep::Done(Value::Object(result)));
        }
        Ok(LoadStep::Ready(Box::new(LoadPlan { entries, cubes, result, single, op_id, n_rows, phases, t0, rss0 })))
    }

    /// Commit a load's plan: the base changes, its history goes to disk and the commit is logged.
    fn load_publish(&mut self, plan: LoadPlan) -> Res<Value> {
        let LoadPlan { entries, cubes, mut result, single, op_id, n_rows, mut phases, t0, rss0 } = plan;
        let lap = |name: &'static str, phases: &mut Vec<(&str, f64)>| phases.push((name, t0.elapsed().as_secs_f64()));

        // Its history file holds each cell's coordinate and old and new value (loadhist.rs).
        self.disk_room(cubes.iter().map(|&c| entries.iter().filter(|(k, ..)| k.0 == c).count() as u64 * (self.meta.cubes[c].dims.len() as u64 * 4 + 60)).sum())?;
        // Commit, as write_cells without a sandbox does: through a private sandbox.
        let mut named = Map::new();
        named.insert("name".into(), json!("load_data"));
        let sid = self.create_sandbox(&named)?["sandbox"].as_str().unwrap().to_string();
        let si = self.sandbox_index(&sid)?;
        let version = self.version + 1;
        // Nothing reads the private sandbox: it goes before the base changes, so its pinned
        // version does not keep every loaded cell's old value in the shared history.
        let sb = self.sandboxes.remove(si);
        self.drop_overlay(sb.overlay);
        lap("entries", &mut phases);
        let applied = self.apply(None, entries.iter().map(|(k, _, new)| (k, new.as_ref())));
        lap("applied", &mut phases);
        applied?;
        // Each cube's history goes to a file of its own, which the commit record names (loadhist.rs).
        let dir = self.persist.as_ref().map(|p| p.dir().to_path_buf());
        let mut descs = Vec::new();
        for &c in &cubes {
            let nd = self.meta.cubes[c].dims.len();
            let mut cells: Vec<(&[u32], Option<V>, Option<&In>)> =
                entries.iter().filter(|(k, ..)| k.0 == c).map(|(k, old, new)| (k.1.as_slice(), *old, new.as_ref())).collect();
            cells.par_sort_unstable_by(|a, b| a.0.cmp(b.0));
            let (hist, desc) = crate::loadhist::LoadHist::write_refs(dir.as_deref(), version, &sid, &op_id, c, nd, &cells)
                .unwrap_or_else(|e| crate::persist::fatal(e));
            self.loads.push(hist);
            descs.push(desc);
        }
        lap("history_files", &mut phases);
        let about = self.about_commit(version, None, &[]);
        let counted: Vec<(usize, bool, usize)> = cubes.iter().map(|&c| (c, false, entries.iter().filter(|(k, ..)| k.0 == c).count())).collect();
        self.index_cells(version, counted);
        let rec = self.persist.is_some().then(|| {
            let mut rec = self.commit_record(version, std::iter::empty(), std::iter::empty());
            rec["loads"] = json!(descs);
            rec["about"] = about;
            rec
        });
        if let Some(p) = self.persist.as_mut() {
            p.count(descs.iter().map(|d| d["bytes"].as_u64().unwrap_or(0)).sum());
        }
        let n_changed = entries.len();
        drop(entries);
        self.version = version;
        result.insert("context".into(), self.context(if single { Some(cubes[0]) } else { None }, None)?);
        result.insert("committed_version".into(), json!(version));
        result.insert("cells_changed".into(), json!(n_changed));
        let result = Value::Object(result);
        if truthy(Some(&op_id)) {
            self.direct_ops.insert(op_key(&op_id), result.clone());
        }
        if let Some(mut rec) = rec {
            if truthy(Some(&op_id)) {
                rec["op"] = json!([op_key(&op_id), result]);
            }
            self.log_commit(rec);
        }
        lap("logged", &mut phases);
        if n_rows >= crate::write::RELEASE_AFTER_CELLS {
            crate::memory::release_freed(); // the rows read, planned and applied are gone
        }
        lap("released", &mut phases);
        crate::log::event(crate::log::Level::Debug, "load_phases", json!({
            "seconds": phases.iter().map(|(n, s)| json!([n, (s * 1000.0).round() / 1000.0])).collect::<Vec<_>>(),
            "rows": n_rows, "resident_mb_before": crate::memory::mb(rss0), "resident_mb_after": crate::memory::mb(crate::memory::resident_bytes()),
            "max_resident_mb": crate::memory::mb(crate::engine::max_rss_bytes())}));
        Ok(result)
    }

    /// load_cube (Nov 28): a new cube and its data from one file (or several with the same
    /// columns). The file's columns other than the value column name existing dimensions, in the
    /// cube's order. The cube is added in a private sandbox and every row checked against it as
    /// load_data checks rows; dry_run reports and changes nothing. Otherwise the cube is committed
    /// and its data loaded with load_data (two versions); refused rows stop it before anything is
    /// committed, unless skip_refused.
    pub fn load_cube(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let op_id = args.get("op_id").cloned().unwrap_or(Value::Null);
        if truthy(Some(&op_id)) {
            if let Some(done) = self.direct_ops.get(&op_key(&op_id)) {
                let mut r = done.as_object().unwrap().clone();
                r.insert("replayed".into(), json!(true));
                return Ok(Value::Object(r));
            }
        }
        self.disk_room(0)?;
        let Some(name) = args.get("cube").and_then(|v| v.as_str()).map(|s| s.split_whitespace().collect::<Vec<_>>().join(" ")).filter(|s| !s.is_empty()) else {
            return Err(api_err("load_cube needs the new cube's name.", vec!["cube".into()], r#"Pass cube, like "Traffic"."#));
        };
        if let Some(c) = self.meta.cubes.iter().find(|c| crate::meta::normalise(&c.name) == crate::meta::normalise(&name) && !c.deleted) {
            return Err(api_err(format!("There is already a cube '{}'.", c.name), vec!["load_data".into()],
                               format!("Load into it with load_data (cube '{}'), or give the new cube another name.", c.name)));
        }
        let files = self.import_files(args.get("file"))?;
        let header = crate::load::read_header(&files[0].1).map_err(|e| self.cube_file_error(&files[0].0, e))?;
        let keys: Vec<String> = header.iter().map(|h| crate::meta::normalise(h)).collect();
        let Some(vcol) = keys.iter().position(|k| crate::load::VALUE_COLUMNS.contains(&k.as_str())) else {
            return Err(data_err_with(format!("File '{}' has no 'value' column.", files[0].0), vec!["value".into()],
                                     format!("Name the values' column 'value' (or '#value'); its header is: {}.", header.join(", "))));
        };
        let live: Vec<String> = self.meta.dimensions.iter().filter(|d| !d.deleted && !d.name.starts_with("#_")).map(|d| d.name.clone()).collect();
        let mut dims: Vec<String> = Vec::new();
        let mut unknown: Vec<String> = Vec::new();
        for (i, h) in header.iter().enumerate() {
            if i == vcol {
                continue;
            }
            match live.iter().find(|d| crate::meta::normalise(d) == keys[i]) {
                Some(d) if dims.contains(d) => {
                    return Err(data_err_with(format!("File '{}' names dimension '{d}' in two columns.", files[0].0), dims.clone(), "Give each dimension one column."));
                }
                Some(d) => dims.push(d.clone()),
                None => unknown.push(h.clone()),
            }
        }
        if !unknown.is_empty() {
            let mut options = Vec::new();
            for u in &unknown {
                options.extend(crate::meta::closest(u, &live, 3));
            }
            if options.is_empty() {
                options = live.clone();
            }
            return Err(data_err_with(
                format!("File '{}' has {} of the model: {}.", files[0].0, if unknown.len() == 1 { "a column that is not a dimension" } else { "columns that are not dimensions" },
                        unknown.iter().map(|u| format!("'{u}'")).collect::<Vec<_>>().join(", ")),
                options,
                "Load each as a dimension first (load_dimension), or rename the column to the dimension's name. Every column but the value column names a dimension of the new cube."));
        }
        if dims.is_empty() {
            return Err(data_err_with(format!("File '{}' has only a value column.", files[0].0), live, "Give it one column per dimension of the new cube and a value column."));
        }
        let mut definition = json!({"name": name, "dimensions": dims});
        for k in ["description", "default_type"] {
            if let Some(v) = args.get(k).filter(|v| !v.is_null()) {
                definition[k] = v.clone();
            }
        }
        let (round, dry_run, skip_refused) = (truthy(args.get("round")), truthy(args.get("dry_run")), truthy(args.get("skip_refused")));
        let comma = match args.get("decimal").filter(|d| !d.is_null()).map(|d| d.as_str()) {
            None => self.meta.settings.decimal == ',',
            Some(Some(".")) => false,
            Some(Some(",")) => true,
            Some(_) => return Err(api_err(format!("Unknown decimal {}.", py_repr(args.get("decimal").unwrap())), vec![".".into(), ",".into()],
                                          "Use \",\" for files that write 1.234,56 (points then group thousands), or \".\" for 1234.56.")),
        };

        // The cube in a private sandbox, and every row checked against it.
        let mut named = Map::new();
        named.insert("name".into(), json!("load_cube"));
        let sid = self.create_sandbox(&named)?["sandbox"].as_str().unwrap().to_string();
        let mut add = Map::new();
        add.insert("sandbox".into(), json!(sid));
        add.insert("cube".into(), definition.clone());
        self.enter(&sid);
        let added = self.add_cube(&add);
        self.leave();
        if let Err(e) = added {
            let _ = self.discard_sandbox(&json!(sid));
            return Err(e);
        }
        // The cube's rules from another tool's rule file, in the same sandbox, before the rows are
        // checked: rows on cells a rule calculates are then refused, as load_data refuses them.
        self.enter(&sid);
        let checked = (|| -> Res<(Vec<(String, Checked)>, usize)> {
            let c = self.meta.cubes.iter().position(|x| x.name == name).ok_or_else(|| api_err("The new cube is missing from its sandbox.", vec![], "Report this; it is a fault in niisa."))?;
            let nd = self.meta.cubes[c].dims.len();
            let checker = Checker::new(self.model(), &self.meta, c, false, round, comma);
            let mut rows = Vec::new();
            for (fname, path) in &files {
                let mine = checker.check_file(path).map_err(|e| self.cube_file_error(fname, e))?;
                rows.extend(mine.into_iter().map(|r| (fname.clone(), r)));
            }
            let mut coords: std::collections::HashSet<Vec<u32>> = Default::default();
            for (_, r) in &rows {
                match &r.res {
                    Ok(Cell::Num(k, v)) if *v != 0 => { coords.insert(k[..nd].to_vec()); }
                    Ok(Cell::Text(k, Some(_))) => { coords.insert(k[..nd].to_vec()); }
                    _ => {}
                }
            }
            Ok((rows, coords.len()))
        })();
        self.leave();
        let (rows, cells) = match checked {
            Ok(x) => x,
            Err(e) => {
                let _ = self.discard_sandbox(&json!(sid));
                return Err(e);
            }
        };
        let (refused, n_refused) = refused_by_reason(rows.iter());
        let n_rows = rows.len();
        let rounded = rows.iter().filter(|(_, r)| r.rounded && r.res.is_ok()).count();
        drop(rows);
        let mut result = Map::new();
        result.insert("cube".into(), json!(name));
        result.insert("dimensions".into(), json!(dims));
        result.insert("files".into(), json!(files.iter().map(|f| f.0.clone()).collect::<Vec<_>>()));
        result.insert("rows".into(), json!(n_rows));
        result.insert("refused".into(), json!(n_refused));
        if n_refused > 0 {
            result.insert("refused_by_reason".into(), Value::Object(refused.clone()));
        }
        if round {
            result.insert("rounded".into(), json!(rounded));
        }
        if dry_run {
            let _ = self.discard_sandbox(&json!(sid));
            result.insert("cells".into(), json!(cells));
            result.insert("dry_run".into(), json!(true));
            let stop = if n_refused > 0 && !skip_refused { " As called, the refused rows would stop it: fix them, or pass round or skip_refused." } else { "" };
            result.insert("note".into(), json!(format!("Nothing was changed (dry_run).{stop} Call again without dry_run to add the cube and load it.")));
            return Ok(Value::Object(result));
        }
        if n_refused > 0 && !skip_refused {
            let _ = self.discard_sandbox(&json!(sid));
            let parts: Vec<String> = refused.iter().map(|(reason, e)| format!("{reason}: {}", e["rows"])).collect();
            return Err(data_err_with(format!("{n_refused} of {n_rows} rows were refused, so the cube was not added: {}.", parts.join("; ")),
                                     vec!["round".into(), "skip_refused".into(), "dry_run".into()],
                                     "Fix the rows, or pass skip_refused: true to load the other rows; dry_run: true lists the refused rows by reason."));
        }
        let committed = self.commit_sandbox(&json!(sid))?;
        result.insert("cube_version".into(), committed["version"].clone());
        let mut load = Map::new();
        load.insert("cube".into(), json!(name));
        load.insert("file".into(), args.get("file").cloned().unwrap_or(Value::Null));
        for k in ["round", "skip_refused", "decimal", "op_id"] {
            if let Some(v) = args.get(k).filter(|v| !v.is_null()) {
                load.insert(k.into(), v.clone());
            }
        }
        match self.load_data(&load) {
            Ok(r) => {
                for k in ["context", "committed_version", "cells_changed", "loaded"] {
                    if let Some(v) = r.get(k) {
                        result.insert(k.into(), v.clone());
                    }
                }
                Ok(Value::Object(result))
            }
            Err(mut e) => {
                e.problem = format!("Cube '{name}' was added (version {}) but its data did not load: {}", result["cube_version"], e.problem);
                Err(e)
            }
        }
    }

    fn cube_file_error(&self, name: &str, e: crate::load::FileError) -> crate::api::ApiError {
        use crate::load::FileError;
        match e {
            FileError::Unreadable(what) => data_err_with(format!("File '{name}' {what}."), vec![], "Save it as UTF-8 CSV (or Parquet) with a header row."),
            FileError::Empty => data_err_with(format!("File '{name}' is empty."), vec![], "Give it a header row and one row per cell."),
            FileError::Columns(problem, header) => data_err_with(format!("File '{name}' {problem}."), vec!["value".into()],
                format!("Every file needs the same columns: one per dimension of the new cube and a value column; its header is: {}.", header.join(", "))),
        }
    }

    /// load_data's `loads`, checked (api.py _load_items): each entry's cube, file, mode ('set'
    /// unless given) and clear.
    fn load_items(&self, loads: &Value) -> Res<Vec<Item>> {
        let keys: Vec<String> = ["cube", "file", "mode", "clear"].iter().map(|k| k.to_string()).collect();
        let example = r#"Write loads like [{"cube": "Sales", "file": "sales.csv"}, {"cube": "Costs", "file": "costs/", "mode": "add"}]."#;
        let list = match loads.as_array() {
            Some(l) if !l.is_empty() => l,
            _ => return Err(api_err("loads must be a list of {cube, file} objects.", keys, example)),
        };
        let mut items = Vec::new();
        for entry in list {
            let Some(e) = entry.as_object() else {
                return Err(api_err(format!("Each entry in loads must be an object, not {}.", py_repr(entry)), keys, example));
            };
            if let Some(extra) = e.keys().find(|k| !keys.contains(k)) {
                return Err(api_err(format!("An entry in loads has an unknown key '{extra}'."), keys,
                                   "Give each entry a cube and a file, and optionally a mode and a clear slice; the other options apply to the whole call."));
            }
            if !truthy(e.get("cube")) {
                return Err(api_err("Each entry in loads needs a cube.", self.seen_cube_names(), example));
            }
            items.push(Item {
                cube: e["cube"].clone(),
                file: e.get("file").cloned(),
                mode: e.get("mode").cloned().unwrap_or(json!("set")),
                clear: e.get("clear").filter(|c| !c.is_null()).cloned(),
            });
        }
        Ok(items)
    }

    /// The error for a file that cannot be read or lacks a column (load.rs check_file).
    fn file_error(&self, c: usize, name: &str, e: crate::load::FileError) -> crate::api::ApiError {
        use crate::load::FileError;
        match e {
            FileError::Unreadable(what) => data_err_with(format!("File '{name}' {what}."), vec![], "Save it as UTF-8 CSV (or Parquet) with a header row."),
            FileError::Empty => data_err_with(format!("File '{name}' is empty."), vec![], "Give it a header row and one row per cell."),
            FileError::Columns(problem, header) => {
                let mut options = self.dim_names(c);
                options.push("value".into());
                data_err_with(
                    format!("File '{name}' {problem}."),
                    options,
                    format!("Name one column after each dimension of '{}' and one 'value'; its header is: {}.", self.meta.cubes[c].name, header.join(", ")),
                )
            }
        }
    }

    /// The import folder: NIISA_IMPORT_DIR, or the server's own.
    pub(crate) fn import_folder(&self) -> Option<PathBuf> {
        match std::env::var("NIISA_IMPORT_DIR") {
            Ok(v) if !v.is_empty() => Some(PathBuf::from(v)),
            _ => self.import_dir.clone(),
        }
    }

    /// The data files load_data's `file` names (api.py _import_files).
    pub(crate) fn import_files(&self, file: Option<&Value>) -> Res<Vec<(String, PathBuf)>> {
        let Some(folder) = self.import_folder() else {
            return Err(api_err("This server has no import folder, so it cannot load files.", vec![],
                               "Start the server with NIISA_IMPORT_DIR set to the folder that holds the files."));
        };
        let shown = folder.display().to_string();
        if !folder.is_dir() {
            return Err(api_err(format!("The import folder {shown} does not exist."), vec![],
                               format!("Create {shown} and put the files to load there, then name them in file.")));
        }
        let or_empty = |v: Vec<String>| if v.is_empty() { vec![EMPTY_FOLDER.to_string()] } else { v };
        let names: Vec<Option<String>> = match file {
            Some(Value::String(s)) => vec![Some(s.clone())],
            Some(Value::Array(a)) => a.iter().map(|v| v.as_str().map(String::from)).collect(),
            _ => vec![],
        };
        if names.is_empty() || names.iter().any(|n| n.as_deref().is_none_or(str::is_empty)) {
            return Err(api_err("load_data needs file: a file or folder name in the import folder, or a list of them.",
                               or_empty(listing(&folder)), "Name files from the import folder."));
        }
        let mut out = Vec::new();
        for name in names.into_iter().flatten() {
            let available = listing(&folder);
            if !safe_name(&name) {
                return Err(api_err(format!("'{name}' is not a name inside the import folder."), or_empty(available),
                                   "Give a file or folder name relative to the import folder, without '..'."));
            }
            let path = folder.join(&name);
            if !path.exists() || !inside(&folder, &path) {
                let mut options = crate::meta::closest(&name, &available, 5);
                if options.is_empty() {
                    options = available.iter().take(10).cloned().collect();
                }
                return Err(api_err(format!("There is no '{name}' in the import folder."), or_empty(options),
                                   format!("Put the file in {shown}, or name one of the files listed.")));
            }
            if path.is_dir() {
                let found = files_in(&path, &name);
                if found.is_empty() {
                    return Err(api_err(format!("Folder '{name}' holds no .csv or .parquet files."), available,
                                       "Put the data files in the folder, or name a file."));
                }
                out.extend(found);
            } else if !is_data(&path) {
                return Err(api_err(format!("'{name}' is not a .csv or .parquet file."), available.into_iter().filter(|n| !n.ends_with('/')).collect(),
                                   "Save the data as CSV (or Parquet) and name that file."));
            } else {
                out.push((name, path));
            }
        }
        Ok(out)
    }

    /// The input cells (numbers and text) in load_data's clear slice, in coordinate order.
    fn clear_cells(&self, c: usize, slice: &Value) -> Res<Vec<Vec<u32>>> {
        let Some(obj) = slice.as_object() else {
            return Err(api_err("clear must be a slice: {dimension: element}.", self.dim_names(c),
                               r#"Write clear like {"Version": "Actual", "Year": "2026"}, or {} for the whole cube."#));
        };
        let nd = self.meta.cubes[c].dims.len();
        let mut keep: Vec<Vec<bool>> = (0..nd).map(|p| vec![true; self.dim(c, p).elements.len()]).collect();
        for (d, e) in obj {
            let p = self.dim_index(c, d)?;
            let dim = self.dim(c, p);
            let id = Self::resolve(dim, &as_str(e))?;
            let mut k = vec![false; dim.elements.len()];
            for (x, _) in dim.leaves_under(id).iter() {
                k[*x as usize] = true;
            }
            keep[p] = k;
        }
        let model = self.model();
        let mut cells: Vec<Vec<u32>> = self
            .engine
            .cells_where(None, c, &keep)
            .map_err(crate::write::internal)?
            .into_iter()
            .map(|(k, _)| k)
            .filter(|k| model.winning(c, k, true).is_none())
            .collect();
        for (k, _) in self.text.cells(None, c) {
            if k.iter().enumerate().all(|(p, &e)| keep[p][e as usize]) {
                cells.push(k);
            }
        }
        cells.sort();
        Ok(cells)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scaled_text_places_the_point() {
        assert_eq!(scaled_text(12345, 2), "123.45");
        assert_eq!(scaled_text(-5, 2), "-0.05");
        assert_eq!(scaled_text(7, 0), "7");
        assert_eq!(scaled_text(100, 3), "0.100");
    }

    #[test]
    fn names_stay_inside_the_folder() {
        for bad in ["", "/etc/passwd", "../x.csv", "a/../../x.csv", "C:x.csv", "a\\b.csv"] {
            assert!(!safe_name(bad), "{bad}");
        }
        for good in ["a.csv", "sub/a.csv", "sub/", "..a.csv"] {
            assert!(safe_name(good), "{good}");
        }
    }
}
