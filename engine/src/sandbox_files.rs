// SPDX-License-Identifier: AGPL-3.0-only
//! Durable sandboxes (docs/durable-sandboxes.md): one file per open sandbox beside the model,
//! `sandboxes/<id>.log`, so open sandboxes come back after a restart, a kill or a crash.
//!
//! Each line is a JSON record and its checksum, as in the commit log. The first record (`full`)
//! holds the whole sandbox; each call that changes it adds a `step` with what that call changed.
//! A record is written before the call is answered, without a flush; a background thread flushes
//! the files written in the last second (the user, Dec 29: a power cut may lose up to a second of
//! sandbox changes, writes are no slower).

use crate::api::{Api, CellKey, Ordered, Sandbox, Work, Write};
use crate::key::Key;
use crate::persist::{opt_in_from, opt_in_json};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::fs::{File, OpenOptions};
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, Once};

pub const DIR: &str = "sandboxes";

/// What a sandbox's file already holds, so a step writes only what changed since.
pub struct SbFile {
    file: Arc<File>,
    path: PathBuf,
    /// A refresh (its own or a commit's, 8a.5c) moves the sandbox onto a newer base: written whole again.
    base_version: u64,
    structure: usize,
    ops: HashSet<String>,
    contested: usize,
    labels_back: usize,
    validated: Option<usize>,
    spread: usize,
    patterns: usize,
    /// The base's spread patterns when last written: a commit that changes them while the sandbox
    /// stands on an older base writes the ones it still reads (`kept`).
    base_patterns: usize,
    /// Step 3: the base's structure changed since the sandbox opened, so its cells are written by
    /// name (cube and element names), to be found again in the base as it is at the next start.
    named: bool,
}

/// The base as a sandbox's file is written against.
pub struct Base<'a> {
    pub patterns: &'a Arc<HashMap<CellKey, crate::api::Pattern>>,
    pub version: u64,
    /// The version of the base's latest structure commit (0: none).
    pub structure: u64,
    /// The model the sandbox's cells are numbered in (its Side's, or the base's).
    pub meta: &'a crate::meta::Meta,
}

impl Base<'_> {
    fn named(&self, sb: &Sandbox) -> bool {
        self.structure > sb.base_version
    }
}

/// A write by name: [cube name, {dimension: element}, value, op_id].
fn push_named(s: &mut String, meta: &crate::meta::Meta, k: &CellKey, w: &Write) {
    s.push('[');
    s.push_str(&Value::String(meta.cubes[k.0].name.clone()).to_string());
    s.push(',');
    s.push_str(&crate::write::names_in(meta, k.0, &k.1).to_string());
    s.push(',');
    match &w.value {
        None => s.push_str("null"),
        Some(crate::api::In::Num(d)) => push_dec(s, d),
        Some(t) => s.push_str(&opt_in_json(Some(t)).to_string()),
    }
    s.push(',');
    s.push_str(&w.op_id.to_string());
    s.push(']');
}

fn pattern_text(k: &CellKey, p: &crate::api::Pattern) -> String {
    let mut s = String::new();
    push_pattern(&mut s, k, p);
    s
}

/// The base's patterns a sandbox on an older base still reads where the base now differs:
/// those it holds (`kept`), and the cells it has none for that the base has since (`unpatterned`).
fn kept_patterns<'a>(work: &'a Work, base: &'a Base) -> (Vec<(&'a CellKey, &'a crate::api::Pattern)>, Vec<&'a CellKey>) {
    let kept = work.patterns.iter().filter(|(k, p)| !work.spread_here.contains(*k) && base.patterns.get(*k).is_none_or(|b| pattern_text(k, b) != pattern_text(k, p))).collect();
    let gone = base.patterns.keys().filter(|k| !work.patterns.contains_key(*k)).collect();
    (kept, gone)
}

fn push_key(s: &mut String, k: &CellKey) {
    s.push('[');
    push_int(s, k.0);
    s.push(',');
    push_coord(s, &k.1);
    s.push(']');
}

/// Files written since the last flush, directories that gained or lost a file, and files to
/// remove (a committed or discarded sandbox's: removed off the call's path, as its commit record
/// names it and a start drops it anyway).
static DIRTY: Mutex<(Vec<Arc<File>>, Vec<PathBuf>, Vec<PathBuf>)> = Mutex::new((Vec::new(), Vec::new(), Vec::new()));
static FLUSHER: Once = Once::new();

fn flush_later(f: &Arc<File>) {
    FLUSHER.call_once(|| {
        std::thread::Builder::new()
            .name("sandbox-flush".into())
            .spawn(|| loop {
                std::thread::sleep(std::time::Duration::from_secs(1));
                flush_now();
            })
            .ok();
    });
    let mut d = DIRTY.lock().unwrap_or_else(|p| p.into_inner());
    if !d.0.iter().any(|x| Arc::ptr_eq(x, f)) {
        d.0.push(f.clone());
    }
}

/// Flush every sandbox file written since the last flush (the background thread, each second).
pub fn flush_now() {
    let (files, mut dirs, gone) = std::mem::take(&mut *DIRTY.lock().unwrap_or_else(|p| p.into_inner()));
    for g in gone {
        let _ = std::fs::remove_file(&g);
        if let Some(d) = g.parent() {
            dirs.push(d.to_path_buf());
        }
    }
    dirs.sort();
    dirs.dedup();
    for f in files {
        let _ = f.sync_data();
    }
    for d in dirs {
        if let Ok(f) = File::open(&d) {
            let _ = f.sync_all();
        }
    }
}

/// A record's line: its small fields as JSON, then the big lists written straight into the text
/// (no JSON value per cell: a spread's record cost about 1 us a cell that way), then its checksum.
fn line(small: &Value, big: &[(&str, &dyn Fn(&mut String))]) -> String {
    let mut body = small.to_string();
    body.pop(); // the closing brace
    for (name, fill) in big {
        if body.len() > 1 {
            body.push(',');
        }
        body.push('"');
        body.push_str(name);
        body.push_str("\":[");
        fill(&mut body);
        body.push(']');
    }
    body.push('}');
    let crc = crc32fast::hash(body.as_bytes());
    use std::fmt::Write as _;
    let _ = write!(body, "\t{crc:08x}\n");
    body
}

fn push_int(s: &mut String, n: impl itoa::Integer) {
    s.push_str(itoa::Buffer::new().format(n));
}

fn push_coord(s: &mut String, c: &[u32]) {
    s.push('[');
    for (i, &e) in c.iter().enumerate() {
        if i > 0 {
            s.push(',');
        }
        push_int(s, e);
    }
    s.push(']');
}

/// A decimal as persist::dec_json writes it: ["coefficient", exponent, negative zero].
fn push_dec(s: &mut String, d: &crate::dec::Dec) {
    use std::fmt::Write as _;
    // most coefficients fit in 64 bits: printed without the big integer's own (slower) printing
    match num_traits::ToPrimitive::to_i64(&d.coef) {
        Some(c) => {
            s.push_str("[\"");
            push_int(s, c);
            s.push_str("\",");
            push_int(s, d.exp);
            s.push_str(if d.neg_zero { ",true]" } else { ",false]" });
        }
        None => {
            let _ = write!(s, "[\"{}\",{},{}]", d.coef, d.exp, d.neg_zero);
        }
    }
}

/// A cell's key and its write, as [cube, coordinate, value (persist::opt_in_json), op_id].
fn push_write(s: &mut String, k: &CellKey, w: &Write) {
    s.push('[');
    push_int(s, k.0);
    s.push(',');
    push_coord(s, &k.1);
    s.push(',');
    match &w.value {
        None => s.push_str("null"),
        Some(crate::api::In::Num(d)) => push_dec(s, d),
        Some(t) => s.push_str(&opt_in_json(Some(t)).to_string()),
    }
    s.push(',');
    if w.op_id.is_null() {
        s.push_str("null");
    } else {
        s.push_str(&w.op_id.to_string());
    }
    s.push(']');
}

/// A spread pattern as [cube, coordinate, persist::pattern_json].
fn push_pattern(s: &mut String, k: &CellKey, p: &crate::api::Pattern) {
    s.push('[');
    push_int(s, k.0);
    s.push(',');
    push_coord(s, &k.1);
    s.push_str(",{\"shares\":[");
    for (i, (c, d)) in p.shares.iter().enumerate() {
        if i > 0 {
            s.push(',');
        }
        s.push('[');
        push_coord(s, c);
        s.push(',');
        push_dec(s, d);
        s.push(']');
    }
    let rest = json!({"version": p.version, "method": p.method, "op_id": p.op_id, "shape_from": p.shape_from}).to_string();
    s.push_str("],");
    s.push_str(&rest[1..]);
    s.push(']');
}

fn push_list<T>(s: &mut String, items: impl Iterator<Item = T>, mut one: impl FnMut(&mut String, T)) {
    for (i, x) in items.enumerate() {
        if i > 0 {
            s.push(',');
        }
        one(s, x);
    }
}

fn key_from(v: &Value) -> Result<CellKey, String> {
    let ci = v[0].as_u64().ok_or("bad cube in a sandbox file")? as usize;
    let coord = v[1].as_array().ok_or("bad cell in a sandbox file")?.iter().map(|e| e.as_u64().map(|e| e as u32)).collect::<Option<Vec<u32>>>()
        .ok_or("bad cell in a sandbox file")?;
    Ok((ci, coord))
}

/// A sandbox's own spread patterns (its spread_here), as the commit log writes them.
fn push_patterns(s: &mut String, work: &Work) {
    push_list(s, work.spread_here.iter().filter_map(|k| work.patterns.get(k).map(|p| (k, p))), |s, (k, p)| push_pattern(s, k, p));
}

/// The whole sandbox, as the first record of its file.
fn full_record(sb: &Sandbox, work: &Work, base: &Base) -> String {
    let small = json!({
        "kind": "full", "id": sb.id, "name": sb.name, "parent": sb.parent, "base_version": sb.base_version,
        "opened": sb.opened, "by": sb.by, "structure": sb.structure, "ops": work.ops, "contested": work.contested,
        "labels_back": work.labels_back, "validated": work.validated, "brought": work.brought.is_some(), "summed": work.summed,
        "named": base.named(sb),
    });
    let named = base.named(sb);
    let writes = |s: &mut String| if named {
        push_list(s, work.writes.iter(), |s, (k, w)| push_named(s, base.meta, k, w))
    } else {
        push_list(s, work.writes.iter(), |s, (k, w)| push_write(s, k, w))
    };
    let patterns = |s: &mut String| if !named { push_patterns(s, work) };
    let mut big: Vec<(&str, &dyn Fn(&mut String))> = vec![("writes", &writes), ("patterns", &patterns)];
    let (kept, gone) = if sb.base_version != base.version && !named { kept_patterns(work, base) } else { (Vec::new(), Vec::new()) };
    let kept_fill = |s: &mut String| push_list(s, kept.iter(), |s, (k, p)| push_pattern(s, k, p));
    let gone_fill = |s: &mut String| push_list(s, gone.iter(), |s, k| push_key(s, k));
    if sb.base_version != base.version && !named {
        big.push(("kept", &kept_fill));
        big.push(("unpatterned", &gone_fill));
    }
    line(&small, &big)
}

impl SbFile {
    /// `again`: the sandbox has a file already (a refresh made its writes anew): the new one is
    /// written beside it and put in its place, so a stop part way keeps the old. A new sandbox's
    /// file is written in place: a first line cut short is no sandbox, and none was answered.
    fn create(dir: &Path, sb: &Sandbox, work: &mut Work, again: bool, base: &Base) -> Result<SbFile, String> {
        let d = dir.join(DIR);
        let path = d.join(format!("{}.log", sb.id));
        work.writes.take_touched();
        let body = full_record(sb, work, base);
        let open = |p: &Path| {
            let mut o = OpenOptions::new();
            o.create(true).append(true);
            if again {
                o.truncate(false);
            }
            o.open(p).or_else(|e| match e.kind() {
                std::io::ErrorKind::NotFound => std::fs::create_dir_all(&d).and_then(|_| o.open(p)),
                _ => Err(e),
            }).map_err(|e| format!("{}: {e}", p.display()))
        };
        let file = if again {
            let tmp = d.join(format!("{}.log.new", sb.id));
            let _ = std::fs::remove_file(&tmp);
            let mut f = open(&tmp)?;
            f.write_all(body.as_bytes()).map_err(|e| format!("{}: {e}", tmp.display()))?;
            std::fs::rename(&tmp, &path).map_err(|e| format!("{}: {e}", path.display()))?;
            f
        } else {
            let mut f = open(&path)?;
            f.set_len(0).map_err(|e| format!("{}: {e}", path.display()))?; // a number used before a stop, never answered
            f.write_all(body.as_bytes()).map_err(|e| format!("{}: {e}", path.display()))?;
            f
        };
        let file = Arc::new(file);
        flush_later(&file);
        DIRTY.lock().unwrap_or_else(|p| p.into_inner()).1.push(d);
        Ok(SbFile {
            file, path, base_version: sb.base_version, structure: sb.structure.len(), ops: work.ops.keys().cloned().collect(), contested: work.contested.len(),
            labels_back: work.labels_back.len(), validated: work.validated, spread: work.spread_here.len(), patterns: Arc::as_ptr(&work.patterns) as usize,
            base_patterns: Arc::as_ptr(base.patterns) as usize, named: base.named(sb),
        })
    }

    /// Write what the sandbox changed since its file was last written; Ok(false) when its
    /// writes were made anew and the file must be written again whole.
    fn step(&mut self, sb: &Sandbox, work: &mut Work, base: &Base) -> Result<bool, String> {
        let Some(mut touched) = work.writes.take_touched() else { return Ok(false) };
        if sb.structure.len() < self.structure || sb.base_version != self.base_version || base.named(sb) != self.named {
            return Ok(false);
        }
        let mut rec = Map::new();
        touched.sort_unstable();
        touched.dedup();
        if sb.structure.len() > self.structure {
            rec.insert("structure".into(), Value::Array(sb.structure[self.structure..].to_vec()));
            self.structure = sb.structure.len();
        }
        if work.ops.len() != self.ops.len() {
            let new: Map<String, Value> = work.ops.iter().filter(|(k, _)| !self.ops.contains(*k)).map(|(k, v)| (k.clone(), v.clone())).collect();
            self.ops.extend(new.keys().cloned());
            rec.insert("ops".into(), Value::Object(new));
        }
        if work.contested.len() != self.contested {
            rec.insert("contested".into(), json!(work.contested));
            self.contested = work.contested.len();
        }
        if work.labels_back.len() != self.labels_back {
            rec.insert("labels_back".into(), json!(work.labels_back));
            self.labels_back = work.labels_back.len();
        }
        if work.validated != self.validated {
            rec.insert("validated".into(), json!(work.validated));
            self.validated = work.validated;
        }
        let ptr = Arc::as_ptr(&work.patterns) as usize;
        let patterns = work.spread_here.len() != self.spread || ptr != self.patterns;
        if patterns {
            (self.spread, self.patterns) = (work.spread_here.len(), ptr);
        }
        let bp = Arc::as_ptr(base.patterns) as usize;
        let kept = bp != self.base_patterns && sb.base_version != base.version && !self.named;
        let patterns = patterns && !self.named;
        self.base_patterns = bp;
        if rec.is_empty() && touched.is_empty() && !patterns && !kept {
            return Ok(true);
        }
        rec.insert("kind".into(), json!("step"));
        let named = self.named;
        let fill_writes = |s: &mut String| push_list(s, touched.iter(), |s, &i| {
            let (k, w) = work.writes.at(i);
            if named { push_named(s, base.meta, k, w) } else { push_write(s, k, w) }
        });
        let fill_patterns = |s: &mut String| push_patterns(s, work);
        let mut big: Vec<(&str, &dyn Fn(&mut String))> = Vec::new();
        if !touched.is_empty() {
            big.push(("writes", &fill_writes));
        }
        if patterns {
            big.push(("patterns", &fill_patterns));
        }
        let (kp, gone) = if kept { kept_patterns(work, base) } else { (Vec::new(), Vec::new()) };
        let kept_fill = |s: &mut String| push_list(s, kp.iter(), |s, (k, p)| push_pattern(s, k, p));
        let gone_fill = |s: &mut String| push_list(s, gone.iter(), |s, k| push_key(s, k));
        if kept {
            big.push(("kept", &kept_fill));
            big.push(("unpatterned", &gone_fill));
        }
        (&*self.file).write_all(line(&Value::Object(rec), &big).as_bytes()).map_err(|e| format!("{}: {e}", self.path.display()))?;
        flush_later(&self.file);
        Ok(true)
    }

    /// A committed sandbox's file goes off the call's path (its commit record names it, so a start
    /// drops it); any other (discarded) goes now, or a stop just after would bring it back.
    fn remove(self, committed: bool) {
        if committed {
            DIRTY.lock().unwrap_or_else(|p| p.into_inner()).2.push(self.path.clone());
        } else {
            let _ = std::fs::remove_file(&self.path);
            if let Some(d) = self.path.parent() {
                DIRTY.lock().unwrap_or_else(|p| p.into_inner()).1.push(d.to_path_buf());
            }
        }
    }
}

/// A sandbox read back from its file.
pub struct Saved {
    pub id: String,
    pub name: String,
    pub parent: String,
    pub base_version: u64,
    pub opened: u64,
    pub by: Value,
    pub structure: Vec<Value>,
    pub writes: Ordered<Write>,
    pub patterns: Vec<(CellKey, crate::api::Pattern)>,
    pub ops: HashMap<String, Value>,
    pub contested: Vec<String>,
    pub labels_back: Vec<Value>,
    pub validated: Option<usize>,
    pub brought: bool,
    pub summed: usize,
    /// On an older base: the base's patterns it still reads where the base now differs, and the
    /// cells it has none for (the latest record's).
    pub kept: Option<(Vec<(CellKey, crate::api::Pattern)>, Vec<CellKey>)>,
    /// Step 3: its cells by name (the base's structure changed since it opened), latest last.
    pub named: Option<Vec<(String, Map<String, Value>, Option<crate::api::In>, Value)>>,
}

/// Its whole records, in order; an unfinished or damaged last line ends it (it was never answered).
fn records(path: &Path) -> Result<Vec<Value>, String> {
    let bytes = std::fs::read(path).map_err(|e| format!("{}: {e}", path.display()))?;
    let mut out = Vec::new();
    for l in bytes.split(|b| *b == b'\n') {
        let Ok(l) = std::str::from_utf8(l) else { break };
        let Some((body, crc)) = l.rsplit_once('\t') else { break };
        if u32::from_str_radix(crc, 16).ok() != Some(crc32fast::hash(body.as_bytes())) {
            break;
        }
        match serde_json::from_str(body) {
            Ok(v) => out.push(v),
            Err(_) => break,
        }
    }
    Ok(out)
}

fn writes_into(writes: &mut Ordered<Write>, v: &Value) -> Result<(), String> {
    for w in v.as_array().into_iter().flatten() {
        writes.insert(key_from(w)?, Write { value: opt_in_from(&w[2])?, op_id: w[3].clone() });
    }
    Ok(())
}

fn patterns_from(v: &Value) -> Result<Vec<(CellKey, crate::api::Pattern)>, String> {
    v.as_array().into_iter().flatten().map(|p| Ok((key_from(p)?, crate::persist::pattern_from(&p[2])?))).collect()
}

/// Read a sandbox file back.
pub fn read(path: &Path) -> Result<Saved, String> {
    let recs = records(path)?;
    let first = recs.first().filter(|r| r["kind"] == "full").ok_or_else(|| format!("{}: no whole first record", path.display()))?;
    let s = |k: &str| first[k].as_str().unwrap_or("").to_string();
    let mut saved = Saved {
        id: s("id"), name: s("name"), parent: s("parent"), base_version: first["base_version"].as_u64().unwrap_or(0),
        opened: first["opened"].as_u64().unwrap_or(0), by: first["by"].clone(),
        structure: first["structure"].as_array().cloned().unwrap_or_default(), writes: Ordered::default(), patterns: Vec::new(),
        ops: HashMap::new(), contested: Vec::new(), labels_back: Vec::new(), validated: None,
        brought: first["brought"].as_bool().unwrap_or(false), summed: first["summed"].as_u64().unwrap_or(0) as usize, kept: None,
        named: first["named"].as_bool().unwrap_or(false).then(Vec::new),
    };
    for r in &recs {
        if let Some(named) = saved.named.as_mut() {
            for w in r["writes"].as_array().into_iter().flatten() {
                let cell = w[1].as_object().cloned().ok_or("bad named cell in a sandbox file")?;
                named.push((w[0].as_str().unwrap_or_default().to_string(), cell, opt_in_from(&w[2])?, w[3].clone()));
            }
        } else {
            writes_into(&mut saved.writes, &r["writes"])?;
        }
        if let Some(ops) = r["ops"].as_object() {
            saved.ops.extend(ops.iter().map(|(k, v)| (k.clone(), v.clone())));
        }
        if r["kind"] == "step" {
            saved.structure.extend(r["structure"].as_array().into_iter().flatten().cloned());
        }
        if let Some(c) = r.get("contested").and_then(|c| c.as_array()) {
            saved.contested = c.iter().filter_map(|x| x.as_str().map(str::to_string)).collect();
        }
        if let Some(l) = r.get("labels_back").and_then(|l| l.as_array()) {
            saved.labels_back = l.clone();
        }
        if let Some(v) = r.get("validated") {
            saved.validated = v.as_u64().map(|n| n as usize);
        }
        if r.get("patterns").is_some() {
            saved.patterns = patterns_from(&r["patterns"])?;
        }
        if r.get("kept").is_some() {
            let gone = r["unpatterned"].as_array().into_iter().flatten().map(key_from).collect::<Result<Vec<_>, _>>()?;
            saved.kept = Some((patterns_from(&r["kept"])?, gone));
        }
    }
    Ok(saved)
}

/// The sandbox files in a model's directory.
pub fn list(dir: &Path) -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = std::fs::read_dir(dir.join(DIR)).into_iter().flatten().flatten().map(|e| e.path())
        .filter(|p| p.extension().is_some_and(|x| x == "log")).collect();
    out.sort();
    out
}

impl<K: Key> Api<K> {
    /// Whether an open sandbox would be lost on a restart: no sandbox files are kept (a server
    /// with no durable folder), or it brought back or summed cells a remove set aside.
    pub fn lost_on_restart(&self, sb: &Sandbox) -> bool {
        self.sandbox_dir().is_none() || sb.work().brought.is_some() || sb.work().summed > 0
    }

    fn sandbox_dir(&self) -> Option<PathBuf> {
        if std::env::var("NIISA_NO_SANDBOX_FILES").is_ok() {
            return None; // for comparison: open sandboxes kept in memory only, as before
        }
        self.persist.as_ref().map(|p| p.dir().to_path_buf())
    }

    /// Bring one sandbox's file up to date (or make it); a failure is logged, and the sandbox
    /// goes on as before (it would then not come back after a restart).
    fn save_one(&self, dir: &Path, sb: &Sandbox, work: &mut Work, files: &mut HashMap<String, SbFile>) {
        let had = files.contains_key(&sb.id);
        let meta = match sb.side {
            Some(sd) if self.entered != Some(sd) => &self.sides[&sd].meta,
            _ => &self.meta,
        };
        let structure = self.structure_history.last().and_then(|h| h["version"].as_u64()).unwrap_or(0);
        let base = Base { patterns: &self.patterns, version: self.version, structure, meta };
        let done = match files.get_mut(&sb.id) {
            Some(f) => f.step(sb, work, &base),
            None => Ok(false),
        };
        let r = match done {
            Ok(true) => Ok(()),
            Ok(false) => SbFile::create(dir, sb, work, had, &base).map(|f| {
                files.insert(sb.id.clone(), f);
            }),
            Err(e) => Err(e),
        };
        if let Err(e) = r {
            crate::log::event(crate::log::Level::Warn, "sandbox_not_saved", json!({"sandbox": sb.id, "problem": e}));
        }
    }

    /// With the model held alone, after a call: every open sandbox's file brought up to date, and
    /// the files of sandboxes no longer open removed.
    pub fn save_sandboxes(&self) {
        let Some(dir) = self.sandbox_dir() else { return };
        let mut files = self.sandbox_files.lock().unwrap_or_else(|p| p.into_inner());
        let open: HashSet<&str> = self.sandboxes.iter().map(|s| s.id.as_str()).collect();
        let gone: Vec<String> = files.keys().filter(|k| !open.contains(k.as_str())).cloned().collect();
        let committed = self.commit_about.get(&self.version).and_then(|a| a["sandbox"]["id"].as_str());
        for g in gone {
            if let Some(f) = files.remove(&g) {
                f.remove(committed == Some(g.as_str()));
            }
        }
        for sb in self.sandboxes.iter() {
            let mut work = sb.work();
            self.save_one(&dir, sb, &mut work, &mut files);
        }
    }

    /// With the model held shared, after a call that changed one sandbox (a write beside others,
    /// or a sandbox opened beside them).
    pub fn save_sandbox(&self, sid: &str) {
        let Some(dir) = self.sandbox_dir() else { return };
        let Some(sb) = self.sandboxes.iter().find(|s| s.id == sid || s.name == sid) else { return };
        let mut work = sb.work();
        let mut files = self.sandbox_files.lock().unwrap_or_else(|p| p.into_inner());
        self.save_one(&dir, sb, &mut work, &mut files);
    }

    /// At the start, after the model is recovered and before any checkpoint: open sandboxes back
    /// from their files. A file of a sandbox since committed goes; so, for now, does one whose
    /// base has moved on or that changed structure (build steps 1b and 2), with a warning.
    pub fn restore_sandboxes(&mut self, dir: &Path) {
        let committed: HashSet<String> = self.commit_about.values().filter_map(|a| a["sandbox"]["id"].as_str().map(str::to_string)).collect();
        let mut restored = Vec::new();
        // By the version of the base each stands on, oldest first (step 1b): the base is put back
        // to each version in turn and the sandboxes on it restored there, then brought forward.
        let mut at: std::collections::BTreeMap<u64, Vec<(PathBuf, Saved)>> = Default::default();
        let mut later: Vec<(PathBuf, Saved)> = Vec::new();
        for path in list(dir) {
            let saved = match read(&path) {
                Ok(s) => s,
                Err(e) => {
                    crate::log::event(crate::log::Level::Warn, "sandbox_not_restored", json!({"file": path.display().to_string(), "problem": e}));
                    let _ = std::fs::remove_file(&path);
                    continue;
                }
            };
            let why = if committed.contains(&saved.id) {
                None
            } else if saved.base_version > self.version {
                Some(format!("it stands on version {}, past the base's {}", saved.base_version, self.version))
            } else if saved.brought || saved.summed > 0 {
                Some("it brought back or summed cells a remove set aside".to_string())
            } else if saved.named.is_some() {
                later.push((path, saved)); // onto the base as it is now (it needs no history), after the others
                continue;
            } else if saved.base_version < self.history_floor {
                Some(format!("the history back to version {} it stands on is no longer kept", saved.base_version))
            } else if !self.structure_since(saved.base_version).is_empty() {
                Some(format!("the base's structure changed since it opened (version {} then, {} now)", saved.base_version, self.version))
            } else {
                at.entry(saved.base_version).or_default().push((path, saved));
                continue;
            };
            if let Some(why) = why {
                crate::log::event(crate::log::Level::Warn, "sandbox_not_restored", json!({"file": path.display().to_string(), "problem": why}));
            }
            let _ = std::fs::remove_file(&path);
        }
        let start = std::time::Instant::now();
        let moved = at.keys().next().is_some_and(|v| *v < self.version);
        let changes = match at.keys().next().filter(|v| **v < self.version) {
            Some(&oldest) => self.changes_since(oldest),
            None => Ok(Vec::new()),
        };
        let changes = match changes {
            Ok(c) => c,
            Err(e) => {
                for (path, _) in at.split_off(&0).into_values().flatten().filter(|(_, s)| s.base_version < self.version) {
                    crate::log::event(crate::log::Level::Warn, "sandbox_not_restored", json!({"file": path.display().to_string(), "problem": e}));
                    let _ = std::fs::remove_file(&path);
                }
                Vec::new()
            }
        };
        let versions: Vec<u64> = at.keys().copied().collect();
        let mut now_at: Option<u64> = None; // where the base stands, when put back (None: now)
        for (i, v) in versions.iter().enumerate() {
            let group = at.remove(v).unwrap();
            let ready = if *v < self.version {
                let r = self.base_to(&changes, now_at, Some(*v));
                if r.is_ok() {
                    now_at = Some(*v);
                }
                r
            } else {
                Ok(())
            };
            for (path, saved) in group {
                let r = ready.clone().and_then(|_| self.restore_one(saved));
                match r {
                    Ok((id, _)) => {
                        self.restored.insert(id.clone(), json!({"at": std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs()), "refreshed_from": null}));
                        restored.push(id)
                    }
                    Err(e) => {
                        crate::log::event(crate::log::Level::Warn, "sandbox_not_restored", json!({"file": path.display().to_string(), "problem": e}));
                        let _ = std::fs::remove_file(&path);
                    }
                }
            }
            let next = versions.get(i + 1).copied().filter(|n| *n < self.version);
            if now_at.is_some() && next.is_none() {
                if let Err(e) = self.base_to(&changes, now_at, None) {
                    crate::persist::fatal(format!("the base could not be brought back to version {} after restoring sandboxes: {e}", self.version));
                }
                now_at = None;
            }
        }
        // Step 3: sandboxes whose base changed structure since they opened, refreshed onto the base
        // as it is now (their cells found by name), as refresh_sandbox would; the log says so.
        for (path, saved) in later {
            let (id, from) = (saved.id.clone(), saved.base_version);
            match self.restore_one(saved) {
                Ok((sid, dropped)) => {
                    crate::log::event(crate::log::Level::Warn, "sandbox_refreshed_at_restore", json!({"sandbox": id, "from_version": from, "to_version": self.version,
                        "writes_dropped": dropped, "why": "the base's structure changed since it opened"}));
                    self.restored.insert(sid.clone(), json!({"at": std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs()), "refreshed_from": from}));
                    restored.push(sid);
                }
                Err(e) => {
                    crate::log::event(crate::log::Level::Warn, "sandbox_not_restored", json!({"file": path.display().to_string(), "problem": e}));
                    let _ = std::fs::remove_file(&path);
                }
            }
        }
        // in the order they were opened, as before the stop (they were restored by base version)
        let mut all = self.sandboxes.take_all();
        all.sort_by_key(|s| s.id.strip_prefix("sb").and_then(|n| n.parse::<u64>().ok()).unwrap_or(u64::MAX));
        for s in all {
            self.sandboxes.push(s);
        }
        if moved {
            eprintln!("{}", json!({"sandboxes_rewound": {"cells": changes.len(), "seconds": start.elapsed().as_secs_f64()}}));
        }
        if !restored.is_empty() {
            crate::log::event(crate::log::Level::Info, "sandboxes_restored", json!({"sandboxes": restored}));
            eprintln!("{}", json!({"sandboxes_restored": restored}));
        }
        self.save_sandboxes(); // each restored file written again whole: no torn end, no steps
    }

    /// Every input cell committed since `version`, with each committed change after it in
    /// version order: (version, value before, value after).
    fn changes_since(&self, version: u64) -> Result<Vec<(CellKey, Vec<(u64, Option<crate::api::V>, Option<crate::api::In>)>)>, String> {
        let mut out: HashMap<CellKey, Vec<(u64, Option<crate::api::V>, Option<crate::api::In>)>> = HashMap::new();
        for (key, entries) in self.history.iter() {
            for e in entries.iter().filter(|e| e.version > version) {
                out.entry(key.clone()).or_default().push((e.version, e.old.clone(), e.new.clone()));
            }
        }
        for load in self.loads.iter().filter(|l| l.version > version) {
            let at: Vec<usize> = (0..load.len()).filter(|&i| load.version_at(i) > version).collect();
            let coords = load.coords_of(&at)?;
            for ((&i, (old, new)), coord) in at.iter().zip(load.entries_of(&at)?).zip(coords) {
                let Some(coord) = coord else { continue };
                out.entry((load.cube, coord)).or_default().push((load.version_at(i), old, new));
            }
        }
        let mut out: Vec<_> = out.into_iter().collect();
        for (_, e) in out.iter_mut() {
            e.sort_by_key(|x| x.0);
        }
        out.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        Ok(out)
    }

    /// Put the base's inputs as they were at version `to` (None: as now), from where they stand
    /// (`from`, None: now), through the base's own write path, so rules and totals follow. Only
    /// cells whose value differs between the two are written. Nothing is recorded in the history
    /// or the log: at the start, before the log is open.
    fn base_to(&mut self, changes: &[(CellKey, Vec<(u64, Option<crate::api::V>, Option<crate::api::In>)>)], from: Option<u64>, to: Option<u64>) -> Result<(), String> {
        // The value at v: what the first change after v replaced; with none after v, the last change's.
        let at = |e: &[(u64, Option<crate::api::V>, Option<crate::api::In>)], v: Option<u64>| -> Result<Option<crate::api::In>, String> {
            match v.and_then(|v| e.iter().find(|x| x.0 > v)) {
                Some(x) => x.1.clone().map(crate::write::v_in).transpose().map_err(|e| e.problem),
                None => Ok(e.last().and_then(|x| x.2.clone())),
            }
        };
        let (a, b) = (from.unwrap_or(u64::MAX), to.unwrap_or(u64::MAX));
        let (lo, hi) = (a.min(b), a.max(b));
        let mut writes: Ordered<Write> = Ordered::default();
        for (k, e) in changes {
            if !e.iter().any(|x| x.0 > lo && x.0 <= hi) {
                continue; // unchanged between the two
            }
            writes.insert(k.clone(), Write { value: at(e, to)?, op_id: Value::Null });
        }
        if writes.is_empty() {
            return Ok(());
        }
        self.apply(None, writes.iter().map(|(k, w)| (k, w.value.as_ref()))).map_err(|e| e.problem)
    }

    /// Restore one sandbox; with cells by name (step 3), onto the base as it is now. Returns its id
    /// and how many of its writes no longer have a cell (an element or cube deleted since).
    fn restore_one(&mut self, mut saved: Saved) -> Result<(String, usize), String> {
        let n: u32 = saved.id.strip_prefix("sb").and_then(|n| n.parse().ok()).ok_or_else(|| format!("bad sandbox id {}", saved.id))?;
        // Step 2: a sandbox that changed structure gets its own model and engine again, from the
        // base as at its version and its operations, as when it made them; its writes are keyed in
        // that model. The replay must give back the same structure, or the sandbox is not restored.
        let named = saved.named.take();
        let old_version = saved.base_version;
        let mut dropped = 0;
        if named.is_some() {
            saved.base_version = self.version;
            saved.kept = None;
            saved.patterns.clear();
        }
        // its cells' names as at the version it opened on, carried through the base's renames and
        // deletes since: a cell whose object was deleted is dropped, never sent to a new one of the name
        let now: Vec<Option<(String, Map<String, Value>)>> =
            named.iter().flatten().map(|(cube, cell, _, _)| self.names_now(old_version, cube, cell)).collect();
        let mut by_name = |meta: &crate::meta::Meta, writes: &mut Ordered<Write>| {
            for ((_, _, value, op_id), at) in named.iter().flatten().zip(&now) {
                match at.as_ref().and_then(|(cube, cell)| key_by_name(meta, cube, cell)) {
                    Some(k) => writes.insert(k, Write { value: value.clone(), op_id: op_id.clone() }),
                    None => dropped += 1,
                }
            }
        };
        let (overlay, side, subsets, structure, mv) = if saved.structure.is_empty() {
            by_name(&self.meta, &mut saved.writes);
            (self.build_overlay(&saved.writes).map_err(|e| e.problem)?, None, self.copy_subsets(), Vec::new(), None)
        } else {
            let ops: Vec<Value> = saved.structure.iter().map(crate::structure::without_was).collect();
            let mut built = self.replay_ops_with(&ops, &Ordered::default(), None, true, None, false, None).map_err(|e| {
                format!("its structure changes no longer apply to the base: {}", e.problem)
            })?;
            if named.is_none() && built.structure != saved.structure {
                return Err("its structure changes no longer give the model it had".into());
            }
            by_name(built.side.as_ref().map_or(&self.meta, |s| &s.meta), &mut saved.writes);
            let (overlay, side) = self.install_overlay(&saved.writes, built.side.take()).map_err(|e| e.problem)?;
            (overlay, side, std::mem::take(&mut built.subsets), std::mem::take(&mut built.structure), Some(built.mv))
        };
        let mut patterns = match &mv {
            Some(mv) if !mv.is_same() => {
                // the base's patterns moved into its model by name (as create_sandbox from_sandbox does)
                let mut out = HashMap::new();
                for (k, p) in self.patterns.iter() {
                    if let (Some(to), Some(p)) = (mv.key(k), mv.pattern(k.0, p)) {
                        out.insert(to, p);
                    }
                }
                out
            }
            _ => (*self.patterns).clone(),
        };
        if let Some((kept, gone)) = saved.kept.filter(|_| mv.as_ref().is_none_or(|m| m.is_same())) {
            for k in gone {
                patterns.remove(&k);
            }
            patterns.extend(kept);
        }
        let mut spread_here = HashSet::new();
        for (k, p) in saved.patterns {
            spread_here.insert(k.clone());
            patterns.insert(k, p);
        }
        let mut writes = saved.writes;
        writes.take_touched();
        let next = self.next.get_mut();
        *next = (*next).max(n + 1);
        self.sandboxes.push(Sandbox {
            id: saved.id.clone(),
            name: saved.name,
            parent: saved.parent,
            base_version: saved.base_version,
            overlay,
            work: std::sync::Mutex::new(Work {
                writes, contested: saved.contested, labels_back: saved.labels_back, ops: saved.ops, validated: saved.validated,
                patterns: Arc::new(patterns), spread_here, brought: None, summed: 0,
            }),
            call: Default::default(),
            subsets,
            structure,
            side,
            opened: saved.opened,
            by: saved.by,
        });
        if side.is_some() {
            // its own engine was built without its writes: they go in now, by its overlay
            let r = {
                let sb = self.sandboxes.last().unwrap();
                let work = sb.work();
                self.apply_in(overlay, work.writes.iter().map(|(k, w)| (k, w.value.as_ref())))
            };
            if let Err(e) = r {
                let _ = self.discard_sandbox(&json!(saved.id));
                return Err(e.problem);
            }
        }
        if named.is_some() {
            // Step 3: built on the base as it is now; the engine's refresh from the version it opened
            // on then finds what its values replace (the overwrite warning) and drops writes to
            // objects deleted since, as refresh_sandbox would have.
            let si = self.sandboxes.len() - 1;
            self.sandboxes[si].base_version = old_version;
            self.filled_since.insert(saved.id.clone());
            if let Err(e) = self.refresh_sandbox_now(&json!(saved.id)) {
                let sb = &mut self.sandboxes[si];
                sb.base_version = self.version;
                sb.work_mut().contested.push(format!("the base's structure changed since it opened at version {old_version} and the restart could not compare: {}", e.problem));
            }
        }
        Ok((saved.id, dropped))
    }
}

/// A cell given by cube and element names, in `meta` (None: a name it no longer has).
fn key_by_name(meta: &crate::meta::Meta, cube: &str, cell: &Map<String, Value>) -> Option<CellKey> {
    let key = crate::meta::normalise(cube);
    let ci = meta.cubes.iter().position(|c| crate::meta::normalise(&c.name) == key)?;
    let mut coord = Vec::with_capacity(meta.cubes[ci].dims.len());
    for &d in &meta.cubes[ci].dims {
        let dim = &meta.dimensions[d];
        let name = cell.iter().find(|(n, _)| crate::meta::normalise(n) == crate::meta::normalise(&dim.name))?.1.as_str()?;
        let e = dim.find(name)?;
        if dim.elements[e as usize].deleted {
            return None;
        }
        coord.push(e);
    }
    Some((ci, coord))
}

impl<K: Key> Api<K> {
    /// A cell's cube, dimension and element names as at version `since`, carried through the
    /// base's renames since; None when one of them was deleted since.
    fn names_now(&self, since: u64, cube: &str, cell: &Map<String, Value>) -> Option<(String, Map<String, Value>)> {
        use crate::meta::normalise as n;
        let mut cube = cube.to_string();
        let mut cell: Vec<(String, String)> = cell.iter().map(|(d, e)| (d.clone(), e.as_str().unwrap_or_default().to_string())).collect();
        let s = |h: &Value, k: &str| h[k].as_str().map(n).unwrap_or_default();
        for h in self.structure_history.iter().filter(|h| h["version"].as_u64().unwrap_or(0) > since) {
            match h["op"].as_str().unwrap_or("") {
                "rename" => {
                    let (from, to) = (s(h, "from"), h["to"].as_str().unwrap_or_default());
                    match h["kind"].as_str().unwrap_or("") {
                        "cube" if n(&cube) == from => cube = to.to_string(),
                        "dimension" => cell.iter_mut().filter(|(d, _)| n(d) == from).for_each(|(d, _)| *d = to.to_string()),
                        "element" => {
                            let dim = s(h, "dimension");
                            cell.iter_mut().filter(|(d, e)| n(d) == dim && n(e) == from).for_each(|(_, e)| *e = to.to_string());
                        }
                        _ => {}
                    }
                }
                "delete_cube" if n(&cube) == s(h, "cube") => return None,
                "delete_dimension" if cell.iter().any(|(d, _)| n(d) == s(h, "dimension")) => return None,
                "delete_element" if cell.iter().any(|(d, e)| n(d) == s(h, "dimension") && n(e) == s(h, "element")) => return None,
                _ => {}
            }
        }
        Some((cube, cell.into_iter().map(|(d, e)| (d, Value::String(e))).collect()))
    }
}
