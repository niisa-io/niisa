// SPDX-License-Identifier: AGPL-3.0-only
//! Durable commits: every commit is in the engine directory's log before it is acknowledged,
//! and survives a restart or a crash.
//!
//! Files in an engine directory, beside model.json, api.json and the cubes' `<Cube>.bin`:
//! - `commits.log`: one line per commit since the last checkpoint, `<json>\t<crc32 hex>\n`,
//!   appended and synced to disk before the commit's reply is sent.
//! - `state.json`: the checkpoint: the base version, commit history, spread patterns, results of
//!   direct writes (for op_id retries) and the next sandbox number, as of the last checkpoint.
//! - `niisa.lock`: held by the process that may write (a durable server, load, compile).
//!
//! A commit record holds every input cell it changed with its old and new value (as history
//! does), so replay needs no rule engine and is exact. Records set values (never add), so
//! replaying a record over a `.bin` that already holds it changes nothing; that is what makes a
//! checkpoint safe to interrupt.
//!
//! Recovery: read state.json, then apply the log's records after its version: to the history
//! and the rest of the API state, and as overrides on the input cells the `.bin` files hold
//! (`Engine::load_with`). Rule results and views are then built as on any start. A last line that
//! is cut short or fails its checksum is a commit that never finished: it was never
//! acknowledged, so it is dropped. A bad line followed by good ones is corruption, and the
//! server refuses to start.
//!
//! Checkpoint: fold the log's cells into each changed cube's `.bin` (written to a temporary
//! file, synced, renamed), then write state.json the same way, then empty the log. A crash at
//! any step leaves the old state.json and the whole log, which replay over whatever `.bin`
//! files were already rewritten.
//!
//! Sandboxes are not durable yet: open sandboxes are lost on restart. Their numbers are not
//! reused: numbers are reserved in blocks (an `ids` record), and a restart continues after the
//! reserved block, so a client holding an old sandbox id gets "no such sandbox" rather than
//! someone else's.

use crate::dec::Dec;
use crate::key::{Key, Packer};
use crate::model::Model;
use num_bigint::BigInt;
use serde_json::{json, Map, Value};
use std::fs::{File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

pub const LOG: &str = "commits.log";
pub const STATE: &str = "state.json";
pub const LOCK: &str = "niisa.lock";
const FORMAT: u64 = 1;
/// Dec 8: a model a restructure_cube remove has changed. Its cube's files are read through the
/// remove's reshape, which builds before it read wrongly (and stopped on), so state.json says 2,
/// which they refuse ("unknown format"); this build reads both, and a checkpoint keeps the 2.
pub const FORMAT_REMOVED: u64 = 2;

/// state.json's format, if it has one.
fn format_in(dir: &Path) -> Option<u64> {
    std::fs::read(dir.join(STATE)).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok()).and_then(|v| v["format"].as_u64())
}

/// state.json written with at least the format it had (a remove's 2 stays).
fn state_bytes(dir: &Path, mut state: Value) -> Result<Vec<u8>, String> {
    if let Some(f) = format_in(dir).filter(|&f| f > FORMAT && f <= FORMAT_REMOVED) {
        state["format"] = json!(f);
    }
    serde_json::to_vec(&state).map_err(|e| e.to_string())
}

/// Mark a model's state.json as one a remove has changed (FORMAT_REMOVED), before the commit
/// that makes the remove is logged.
pub fn mark_removed(dir: &Path) -> Result<(), String> {
    let path = dir.join(STATE);
    if format_in(dir) == Some(FORMAT_REMOVED) || !path.exists() {
        return Ok(());
    }
    let mut v = crate::integrity::read_json(&path)?;
    v["format"] = json!(FORMAT_REMOVED);
    crate::integrity::write_json(&path, serde_json::to_vec(&v).map_err(|e| e.to_string())?)
}
/// Sandbox numbers reserved per `ids` record.
const ID_BLOCK: u64 = 64;
/// Checkpoint once the log passes this many bytes (NIISA_CHECKPOINT_BYTES).
const CHECKPOINT_BYTES: u64 = 64 << 20;

/// NIISA_TEST_SLOW_CHECKPOINT (tests): a checkpoint long enough to read beside, either way.
fn slow_checkpoint_for_tests() {
    if std::env::var("NIISA_TEST_SLOW_CHECKPOINT").is_ok() {
        std::thread::sleep(std::time::Duration::from_millis(1500));
    }
}

/// NIISA_CHECKPOINT_INLINE=1: checkpoint inside the commit, the model held alone, as before Dec 4.
fn checkpoint_inline() -> bool {
    std::env::var("NIISA_CHECKPOINT_INLINE").is_ok_and(|v| v == "1")
}

// ----- checksums, crash points, files ---------------------------------------------------------

const fn crc_table() -> [u32; 256] {
    let mut t = [0u32; 256];
    let mut i = 0;
    while i < 256 {
        let mut c = i as u32;
        let mut k = 0;
        while k < 8 {
            c = if c & 1 != 0 { 0xEDB8_8320 ^ (c >> 1) } else { c >> 1 };
            k += 1;
        }
        t[i] = c;
        i += 1;
    }
    t
}

static CRC: [u32; 256] = crc_table();

/// CRC-32 (IEEE), as zlib computes it.
pub fn crc32(bytes: &[u8]) -> u32 {
    let mut c = !0u32;
    for &b in bytes {
        c = CRC[((c ^ b as u32) & 0xff) as usize] ^ (c >> 8);
    }
    !c
}

static CRASH_SEEN: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// For crash tests: NIISA_CRASH_AT=point[:n] ends the process, with no cleanup, the n-th time
/// (default first) execution reaches `point`.
pub fn crash_point(point: &str) {
    if crash_due(point) {
        crash(point);
    }
}

/// Counts a pass through `point`: true when this is the pass to crash at.
fn crash_due(point: &str) -> bool {
    let Ok(spec) = std::env::var("NIISA_CRASH_AT") else { return false };
    let (name, n) = match spec.split_once(':') {
        Some((p, n)) => (p.to_string(), n.parse::<u64>().unwrap_or(1)),
        None => (spec, 1),
    };
    name == point && CRASH_SEEN.fetch_add(1, std::sync::atomic::Ordering::SeqCst) + 1 == n
}

fn crash(point: &str) -> ! {
    eprintln!("niisa: crash test at {point}");
    unsafe { libc::_exit(86) }
}

pub(crate) fn sync_dir(dir: &Path) -> Result<(), String> {
    File::open(dir).and_then(|d| d.sync_all()).map_err(|e| format!("{}: {e}", dir.display()))
}

/// Write a file whole: to a temporary file, synced, then renamed over the old one.
pub fn write_atomic(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let tmp = path.with_extension(format!("{}.tmp", path.extension().and_then(|e| e.to_str()).unwrap_or("")));
    let mut f = File::create(&tmp).map_err(|e| format!("{}: {e}", tmp.display()))?;
    f.write_all(bytes).and_then(|_| f.sync_all()).map_err(|e| format!("{}: {e}", tmp.display()))?;
    drop(f);
    std::fs::rename(&tmp, path).map_err(|e| format!("{}: {e}", path.display()))?;
    sync_dir(path.parent().unwrap_or(Path::new(".")))
}

/// Make a folder (and those above it), its name synced in its parent, so a file written into it
/// is still found after a power cut.
pub fn make_dir(dir: &Path) -> Result<(), String> {
    if dir.is_dir() {
        return Ok(());
    }
    std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    sync_dir(dir.parent().unwrap_or(Path::new(".")))
}

/// Sync every file and folder under `dir`, and `dir`.
fn sync_tree(dir: &Path) -> Result<(), String> {
    for e in std::fs::read_dir(dir).map_err(|e| format!("{}: {e}", dir.display()))? {
        let e = e.map_err(|e| format!("{}: {e}", dir.display()))?;
        let kind = e.file_type().map_err(|e| format!("{}: {e}", dir.display()))?;
        if kind.is_dir() {
            sync_tree(&e.path())?;
        } else if kind.is_file() {
            File::open(e.path()).and_then(|f| f.sync_all()).map_err(|x| format!("{}: {x}", e.path().display()))?;
        }
    }
    sync_dir(dir)
}

/// Put a folder made aside (`tmp`, beside `target`) in its place: everything in it is on the disk
/// before its name is, so after a kill or a power cut it is there whole or not at all.
pub fn publish(tmp: &Path, target: &Path) -> Result<(), String> {
    sync_tree(tmp)?;
    crash_point("publish");
    move_dir(tmp, target)
}

/// Rename a folder, synced: once this returns, a power cut does not undo it.
pub fn move_dir(from: &Path, to: &Path) -> Result<(), String> {
    std::fs::rename(from, to).map_err(|e| format!("{} to {}: {e}", from.display(), to.display()))?;
    let (a, b) = (from.parent().unwrap_or(Path::new(".")), to.parent().unwrap_or(Path::new(".")));
    sync_dir(b)?; // first where it went: never in neither place
    if a != b { sync_dir(a) } else { Ok(()) }
}

/// There while `niisa compile` writes a new engine directory: what it has written so far would
/// open as a model with empty cubes.
pub const COMPILING: &str = "compiling.json";
/// There while a model's files get a new name ({"name": ...}); opening the model finishes it.
pub const RENAMING: &str = "renaming.json";

/// Remove a marker file, synced.
pub fn clear_mark(dir: &Path, mark: &str) -> Result<(), String> {
    match std::fs::remove_file(dir.join(mark)) {
        Ok(()) => sync_dir(dir),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(format!("{}: {e}", dir.join(mark).display())),
    }
}

/// Refuse an engine directory whose compile or rename was cut short.
pub fn whole(dir: &Path) -> Result<(), String> {
    if dir.join(COMPILING).exists() {
        return Err(format!("{}: compiling this model was cut short or failed, so some of its data is not in it. Compile it again (niisa compile MODEL_DIR).", dir.display()));
    }
    if dir.join(RENAMING).exists() {
        return Err(format!("{}: renaming this model was cut short. Starting the server (or niisa repair --apply) finishes it; nothing is lost.", dir.display()));
    }
    Ok(())
}

/// Write a model's new name into its files: engine files (checksummed), the model's own
/// model.json beside them, and state.json's stamp of them. The four cannot change at once, so
/// renaming.json says what is under way until all have: cut short, finish_rename does it again.
pub fn rename_files(engine: &Path, name: &str) -> Result<(), String> {
    crate::integrity::write_json(&engine.join(RENAMING), json!({"name": name}).to_string().into_bytes())?;
    crash_point("rename-marked");
    let set_name = |path: &Path, own: bool| -> Result<(), String> {
        if !path.exists() {
            return Ok(());
        }
        let mut v = crate::integrity::read_json(path)?;
        match v.as_object_mut() {
            Some(m) if m.contains_key("name") => m.insert("name".into(), json!(name)),
            _ => return Ok(()),
        };
        let text = (serde_json::to_string_pretty(&v).unwrap() + "\n").into_bytes();
        if own { crate::integrity::write_json(path, text) } else { write_atomic(path, &text) }
    };
    for f in ["api.json", "source.json", "model.json"] {
        set_name(&engine.join(f), true)?;
        crash_point("rename-file");
    }
    if let Some(d) = engine.parent() {
        set_name(&d.join("model.json"), false)?; // the user's document: no checksum
    }
    // The commits stand: only the name changed (as niisa compile keeping commits stamps).
    rehash_state(engine)?;
    crash_point("rename-stamped");
    clear_mark(engine, RENAMING)
}

/// Finish a rename that a kill or a power cut stopped (rename_files); true if there was one.
pub fn finish_rename(engine: &Path) -> Result<bool, String> {
    let mark = engine.join(RENAMING);
    if !mark.exists() {
        return Ok(false);
    }
    let _lock = lock(engine)?;
    if !mark.exists() {
        return Ok(false); // another process finished it
    }
    let v = crate::integrity::read_json(&mark)?;
    let name = v["name"].as_str().ok_or_else(|| format!("{}: no name", mark.display()))?;
    rename_files(engine, name)?;
    crate::log::event(crate::log::Level::Warn, "rename_finished", json!({"model": name, "dir": engine.display().to_string()}));
    Ok(true)
}

/// Remove what a killed server left of models it was making (.new-PID, .import-PID); one whose
/// process still runs is left alone.
pub fn remove_unfinished(folder: &Path) {
    for e in std::fs::read_dir(folder).into_iter().flatten().flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        let Some(pid) = [".new-", ".import-"].iter().find_map(|p| name.strip_prefix(p)).and_then(|p| p.parse::<i32>().ok()).filter(|p| *p > 0) else { continue };
        let runs = pid != std::process::id() as i32
            && (unsafe { libc::kill(pid, 0) } == 0 || std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM));
        if !runs && std::fs::remove_dir_all(e.path()).is_ok() {
            crate::log::event(crate::log::Level::Info, "unfinished_removed", json!({"dir": e.path().display().to_string()}));
        }
    }
}

/// The exclusive lock on an engine directory, held while the file is open. Fails at once if
/// another process holds it.
pub fn lock(dir: &Path) -> Result<File, String> {
    use std::os::unix::io::AsRawFd;
    let path = dir.join(LOCK);
    let f = OpenOptions::new().create(true).truncate(false).write(true).open(&path).map_err(|e| format!("{}: {e}", path.display()))?;
    if unsafe { libc::flock(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        let err = std::io::Error::last_os_error();
        return match err.raw_os_error() {
            Some(libc::EWOULDBLOCK) => Err(format!(
                "{} is in use by another niisa process (a server, load or compile); stop it first",
                dir.display()
            )),
            // Some file systems (exFAT, network shares) have no locks: go on, unprotected.
            Some(libc::ENOTSUP) | Some(libc::EOPNOTSUPP) => {
                eprintln!("niisa: warning: {} cannot be locked on this file system; run one niisa process on it at a time", dir.display());
                Ok(f)
            }
            _ => Err(format!("{}: {err}", path.display())),
        };
    }
    Ok(f)
}

fn model_hash(dir: &Path) -> Result<String, String> {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for name in ["model.json", "api.json"] {
        let path = dir.join(name);
        let bytes = std::fs::read(&path).map_err(|e| format!("{}: {e}", path.display()))?;
        crate::integrity::check_bytes(&path, &bytes)?;
        for b in bytes.iter().chain(std::iter::once(&0xffu8)) {
            h ^= *b as u64;
            h = h.wrapping_mul(0x0100_0000_01b3);
        }
    }
    Ok(format!("{h:016x}"))
}

// ----- values as JSON ---------------------------------------------------------------------------

/// A decimal exactly: [coefficient, exponent, negative zero].
pub fn dec_json(d: &Dec) -> Value {
    json!([d.coef.to_string(), d.exp, d.neg_zero])
}

pub fn dec_from(v: &Value) -> Result<Dec, String> {
    let bad = || format!("bad decimal in the log: {v}");
    let a = v.as_array().filter(|a| a.len() == 3).ok_or_else(bad)?;
    Ok(Dec {
        coef: a[0].as_str().and_then(|s| s.parse::<BigInt>().ok()).ok_or_else(bad)?,
        exp: a[1].as_i64().ok_or_else(bad)?,
        neg_zero: a[2].as_bool().ok_or_else(bad)?,
    })
}


/// A written value: a decimal as dec_json, or text as ["text", "..."].
pub fn opt_in_json(v: Option<&In>) -> Value {
    match v {
        None => Value::Null,
        Some(In::Num(d)) => dec_json(d),
        Some(In::Text(id)) => json!(["text", &*crate::text::get(*id)]),
    }
}

pub fn opt_in_from(v: &Value) -> Result<Option<In>, String> {
    if v.is_null() {
        return Ok(None);
    }
    if v[0] == "text" {
        return v[1].as_str().map(|s| Some(In::Text(crate::text::intern(s)))).ok_or_else(|| format!("bad text in the log: {v}"));
    }
    dec_from(v).map(|d| Some(In::Num(d)))
}

/// A cell key as the state's map key.
pub fn key_text(cube: usize, coord: &[u32]) -> String {
    let c: Vec<String> = coord.iter().map(|e| e.to_string()).collect();
    format!("{cube}:{}", c.join(","))
}

pub fn coord_from(v: &Value) -> Result<Vec<u32>, String> {
    v.as_array()
        .and_then(|a| a.iter().map(|e| e.as_u64().and_then(|x| u32::try_from(x).ok())).collect::<Option<Vec<u32>>>())
        .ok_or_else(|| format!("bad coordinate in the log: {v}"))
}

// ----- the durable state ------------------------------------------------------------------------

/// The API state a checkpoint keeps, as JSON in the forms the log uses.
/// - history: key -> [cube, coord, [[version, sandbox, op_id, old, new], ...]], in first-commit order
/// - patterns: key -> [cube, coord, pattern]
/// - direct_ops: op key -> the result of the direct write
/// - structure: committed structure operations in order, each [history entry, resolved
///   definition or null] (8a.1; absent in state files and records written before it)
/// - commits: version -> {"ts", "run"}: when each commit was made and by which server run, for
///   audit (absent before logging part 1; records without a time add nothing)
/// - history_floor, dropped (Dec 8, the history cutoff): the newest version whose history was
///   dropped, and each dropped version's cell counts per cube, [version, cube, text, cells], for
///   Activity (absent until a checkpoint first drops history)
#[derive(Default)]
pub struct Doc {
    pub version: u64,
    pub next: u64,
    pub history: Map<String, Value>,
    pub patterns: Map<String, Value>,
    pub direct_ops: Map<String, Value>,
    pub structure: Vec<Value>,
    pub commits: Map<String, Value>,
    /// load_data commits' histories: how each record's `load` describes its file (loadhist.rs).
    pub loads: Vec<Value>,
    /// Dec 6: the committed reshapes of cubes, in order (structure::Reshape as JSON): what was
    /// written before each is read through it.
    pub reshapes: Vec<Value>,
    /// Dec 8: the history cutoff (history_days): versions up to this one have no history kept.
    pub history_floor: u64,
    pub dropped: Vec<Value>,
}

impl Doc {
    fn from_state(v: &Value) -> Result<Doc, String> {
        let obj = |name: &str| v[name].as_object().cloned().ok_or(format!("state.json: no {name}"));
        Ok(Doc {
            version: v["version"].as_u64().ok_or("state.json: no version")?,
            next: v["next"].as_u64().ok_or("state.json: no next")?,
            history: obj("history")?,
            patterns: obj("patterns")?,
            direct_ops: obj("direct_ops")?,
            structure: match v.get("structure") {
                None => Vec::new(),
                Some(s) => s.as_array().cloned().ok_or("state.json: structure is not a list")?,
            },
            commits: v.get("commits").and_then(|c| c.as_object()).cloned().unwrap_or_default(),
            loads: match v.get("loads") {
                None => Vec::new(),
                Some(l) => l.as_array().cloned().ok_or("state.json: loads is not a list")?,
            },
            reshapes: match v.get("reshapes") {
                None => Vec::new(),
                Some(l) => l.as_array().cloned().ok_or("state.json: reshapes is not a list")?,
            },
            history_floor: v.get("history_floor").and_then(|f| f.as_u64()).unwrap_or(0),
            dropped: v.get("dropped").and_then(|d| d.as_array()).cloned().unwrap_or_default(),
        })
    }

    /// The committed reshapes, parsed.
    pub fn reshape_list(&self) -> Result<Vec<crate::structure::Reshape>, String> {
        self.reshapes.iter().map(crate::structure::Reshape::from_json).collect()
    }

    /// A reshape record's: the history and spread patterns of its cubes go to their cells in the
    /// new shape (api.py _reshape_history), moved after the others; those with nowhere to go are
    /// dropped. Before the record's own entries, which have the new shape.
    fn reshape(&mut self, list: &[Value]) -> Result<(), String> {
        for v in list {
            let r = crate::structure::Reshape::from_json(v)?;
            for map in [&mut self.history, &mut self.patterns] {
                // One pass, the others kept in order (Dec 6: a shift_remove per entry of the cube
                // was quadratic: a restart after an add on a 1.8M-cell cube took 389 s, not 18).
                let mut kept = Map::with_capacity(map.len());
                let mut moved = Vec::new();
                for (k, mut item) in std::mem::take(map) {
                    if item[0].as_u64() != Some(r.cube as u64) {
                        kept.insert(k, item);
                        continue;
                    }
                    let Some(to) = r.forward(&coord_from(&item[1])?) else { continue };
                    if let Some(shares) = item[2].get_mut("shares").and_then(|s| s.as_array_mut()) {
                        let mut ok = true;
                        for sh in shares.iter_mut() {
                            match r.forward(&coord_from(&sh[0])?) {
                                Some(c) => sh[0] = json!(c),
                                None => ok = false,
                            }
                        }
                        if !ok {
                            continue;
                        }
                    }
                    item[1] = json!(to);
                    moved.push((key_text(r.cube, &to), item));
                }
                for (k, item) in moved {
                    kept.insert(k, item);
                }
                *map = kept;
            }
            self.reshapes.push(v.clone());
        }
        Ok(())
    }

    fn to_state(&self, hash: &str) -> Value {
        let mut out = json!({"format": FORMAT, "model": hash, "version": self.version, "next": self.next,
               "history": self.history, "patterns": self.patterns, "direct_ops": self.direct_ops, "structure": self.structure,
               "commits": self.commits, "loads": self.loads});
        if !self.reshapes.is_empty() {
            out["reshapes"] = json!(self.reshapes);
        }
        if self.history_floor > 0 {
            out["history_floor"] = json!(self.history_floor);
            out["dropped"] = json!(self.dropped);
        }
        out
    }

    /// Apply one log record.
    fn apply(&mut self, rec: &Value) -> Result<(), String> {
        let next = rec["next"].as_u64().ok_or("log record without next")?;
        match rec["kind"].as_str() {
            Some("ids") => {}
            Some("commit") => {
                let v = rec["v"].as_u64().ok_or("commit record without a version")?;
                if v != self.version + 1 {
                    return Err(format!("the log jumps from version {} to {v}", self.version));
                }
                if let Some(list) = rec.get("reshape") {
                    self.reshape(list.as_array().ok_or("commit record with bad reshape")?)?;
                }
                for e in rec["entries"].as_array().ok_or("commit record without entries")? {
                    let (cube, coord) = (e[0].as_u64().ok_or("bad entry")? as usize, coord_from(&e[1])?);
                    let slot = self.history.entry(key_text(cube, &coord)).or_insert_with(|| json!([cube, coord, []]));
                    slot[2].as_array_mut().ok_or("bad history")?.push(e[2].clone());
                }
                for p in rec["patterns"].as_array().ok_or("commit record without patterns")? {
                    let (cube, coord) = (p[0].as_u64().ok_or("bad pattern")? as usize, coord_from(&p[1])?);
                    self.patterns.insert(key_text(cube, &coord), p.clone());
                }
                if let Some(op) = rec.get("op").and_then(|o| o.as_array()) {
                    self.direct_ops.insert(op[0].as_str().ok_or("bad op")?.to_string(), op[1].clone());
                }
                if let Some(ts) = rec.get("ts").filter(|t| t.is_string()) {
                    let mut c = json!({"ts": ts, "run": rec.get("run").cloned().unwrap_or(Value::Null)});
                    if let Some(about) = rec.get("about") {
                        c["about"] = about.clone();
                    }
                    self.commits.insert(v.to_string(), c);
                }
                if let Some(loads) = rec.get("loads") {
                    self.loads.extend(loads.as_array().ok_or("commit record with bad loads")?.iter().cloned());
                }
                if let Some(ops) = rec.get("structure") {
                    self.structure.extend(ops.as_array().ok_or("commit record with bad structure")?.iter().cloned());
                }
                self.version = v;
            }
            _ => return Err(format!("unknown log record: {rec}")),
        }
        self.next = self.next.max(next);
        Ok(())
    }
}

/// What a directory holds: the state with the log applied, and the log records after the
/// state's version (whose cells the `.bin` files may not hold yet).
pub struct Recovered {
    pub doc: Doc,
    pub records: Vec<Value>,
    /// Bytes of the log up to the end of its last good record.
    pub log_good: u64,
    pub log_len: u64,
    hash: String,
    /// The version state.json holds: commits up to it are in the data files already.
    pub state_version: u64,
    /// state.json says the directory has a list of its files (manifest.rs).
    listed: bool,
}

/// A line of the log (without its newline) whose checksum matches: the record's JSON.
fn checked(line: &[u8]) -> Option<&[u8]> {
    let tab = line.iter().rposition(|&b| b == b'\t')?;
    let crc = u32::from_str_radix(std::str::from_utf8(&line[tab + 1..]).ok()?, 16).ok()?;
    (crc32(&line[..tab]) == crc).then_some(&line[..tab])
}

/// Whether the bytes after the log's last good record were a record written in full, and damaged
/// since (Dec 19): they end with its newline, or the newline itself is what changed. Such a commit
/// may have been acknowledged. A write cut short (a crash) has no newline, and never was.
pub fn written_in_full(tail: &[u8]) -> bool {
    match tail.split_last() {
        Some((b'\n', _)) => true,
        Some((_, line)) => checked(line).is_some(),
        None => false,
    }
}

/// The log's records and where the good part ends. An unfinished last line is dropped; a damaged
/// one is refused (written_in_full).
fn read_log(path: &Path) -> Result<(Vec<Value>, u64, u64), String> {
    read_log_with(path, false)
}

fn read_log_with(path: &Path, light: bool) -> Result<(Vec<Value>, u64, u64), String> {
    let mut bytes = Vec::new();
    match File::open(path) {
        Ok(mut f) => f.read_to_end(&mut bytes).map_err(|e| format!("{}: {e}", path.display()))?,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok((Vec::new(), 0, 0)),
        Err(e) => return Err(format!("{}: {e}", path.display())),
    };
    let parse = |line: &[u8]| -> Option<Value> {
        let body = checked(line)?;
        if light { light_record(body) } else { serde_json::from_slice(body).ok() }
    };
    let mut records = Vec::new();
    let mut at = 0usize;
    while at < bytes.len() {
        let end = bytes[at..].iter().position(|&b| b == b'\n').map(|i| at + i);
        let good = end.and_then(|e| parse(&bytes[at..e]));
        match (end, good) {
            (Some(e), Some(rec)) => {
                records.push(rec);
                at = e + 1;
            }
            // The last line: a commit that never finished, or one that did and is damaged.
            (end, _) if end.is_none_or(|e| e + 1 == bytes.len()) => {
                if written_in_full(&bytes[at..]) {
                    return Err(format!(
                        "{}: the last record (record {}, byte {at}) is damaged; the log is corrupt. It was written in full, so it may hold a commit that was acknowledged, and it is not dropped. Restore the model's folder from a backup, or run niisa repair on it, which sets this record aside and opens the model at the version before it",
                        path.display(),
                        records.len() + 1
                    ));
                }
                break;
            }
            _ => {
                return Err(format!(
                    "{}: record {} is damaged and later records follow; the log is corrupt (byte {at})",
                    path.display(),
                    records.len() + 1
                ))
            }
        }
    }
    Ok((records, at as u64, bytes.len() as u64))
}

/// A log record's JSON without its "entries" (its cells' history), which is skipped as it is read,
/// never built: the server holds those entries already, typed (checkpoint_from).
fn light_record(body: &[u8]) -> Option<Value> {
    use serde::de::{Deserializer, IgnoredAny, MapAccess, Visitor};
    struct Light;
    impl<'de> Visitor<'de> for Light {
        type Value = Map<String, Value>;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("a log record")
        }
        fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
            let mut out = Map::new();
            while let Some(key) = map.next_key::<String>()? {
                if key == "entries" {
                    map.next_value::<IgnoredAny>()?;
                    out.insert(key, Value::Array(Vec::new()));
                } else {
                    let v = map.next_value::<Value>()?;
                    out.insert(key, v);
                }
            }
            Ok(out)
        }
    }
    let mut de = serde_json::Deserializer::from_slice(body);
    de.deserialize_map(Light).ok().map(Value::Object)
}

/// Read a directory's durable state (no lock, no changes to files).
pub fn recover(dir: &Path) -> Result<Recovered, String> {
    recover_with(dir, true)
}

/// recover, optionally without checking that the state was made with the directory's model files
/// (niisa compile keeping commits: its additive check and the ledger stand in for that check, and
/// an interrupted compile leaves the stamp behind).
pub fn recover_with(dir: &Path, check_model: bool) -> Result<Recovered, String> {
    recover_light(dir, check_model, false)
}

/// recover_with; light: the log's records without their entries (so `doc.history` holds only
/// what state.json held).
fn recover_light(dir: &Path, check_model: bool, light: bool) -> Result<Recovered, String> {
    if check_model && !light {
        whole(dir)?;
    }
    let hash = model_hash(dir)?;
    for name in ["source.json", SOURCE_VERSION] {
        let p = dir.join(name);
        if !light && p.exists() {
            crate::integrity::verify(&p)?;
        }
    }
    let state_path = dir.join(STATE);
    let mut listed = false;
    let mut doc = if state_path.exists() {
        let v = crate::integrity::read_json(&state_path)?;
        listed = v["files"] == true;
        if !matches!(v["format"].as_u64(), Some(FORMAT | FORMAT_REMOVED)) {
            return Err(format!("{}: unknown format {}", state_path.display(), v["format"]));
        }
        if check_model && v["model"].as_str() != Some(hash.as_str()) {
            return Err(format!(
                "{} holds commits made with a different model.json or api.json. Compile the model into it again (niisa compile MODEL_DIR --out DIR keeps the commits when the change only adds), restore the model files that made them, or start over without them: niisa compile MODEL_DIR --discard-commits (this deletes the commits)",
                dir.display()
            ));
        }
        Doc::from_state(&v)?
    } else {
        Doc::default()
    };
    crate::manifest::check(dir, crate::manifest::State { there: state_path.exists(), version: doc.version, listed })?;
    let state_version = doc.version;
    let (all, log_good, log_len) = read_log_with(&dir.join(LOG), light)?;
    let mut records = Vec::new();
    for rec in all {
        // Commits the state already holds (a checkpoint that stopped before emptying the log).
        if rec["kind"] == "commit" && rec["v"].as_u64().is_some_and(|v| v <= doc.version) {
            continue;
        }
        doc.apply(&rec)?;
        records.push(rec);
    }
    Ok(Recovered { doc, records, log_good, log_len, hash, state_version, listed })
}

/// Stamp a directory's state with the model files it now holds (niisa compile keeping commits,
/// 8a.2: after an additive change, which leaves every id and committed value valid).
pub fn rehash_state(dir: &Path) -> Result<(), String> {
    let path = dir.join(STATE);
    if !path.exists() {
        return Ok(());
    }
    let mut v = crate::integrity::read_json(&path)?;
    v["model"] = json!(model_hash(dir)?);
    crate::integrity::write_json(&path, serde_json::to_vec(&v).map_err(|e| e.to_string())?)
}

/// The version through which committed structure operations are already in source.json:
/// `niisa compile` keeping commits writes the new document, which then stands for every earlier
/// operation (source-version.json; absent: 0, so every operation is replayed).
pub const SOURCE_VERSION: &str = "source-version.json";

pub fn structure_from(dir: &Path) -> u64 {
    std::fs::read(dir.join(SOURCE_VERSION)).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok())
        .and_then(|v| v["version"].as_u64()).unwrap_or(0)
}

pub fn set_structure_from(dir: &Path, version: u64) -> Result<(), String> {
    crate::integrity::write_json(&dir.join(SOURCE_VERSION), json!({"version": version}).to_string().into_bytes())
}

/// The committed structure operations after `from`, as operations (stage plan 8a.3).
fn pending_ops(structure: &[Value], from: u64) -> Vec<Value> {
    structure.iter().map(|item| &item[0]).filter(|h| h["version"].as_u64().unwrap_or(0) > from).map(op_of).collect()
}

/// A committed operation's history entry as the operation (without version, sandbox and was).
fn op_of(h: &Value) -> Value {
    let mut op = h.as_object().cloned().unwrap_or_default();
    for k in ["version", "sandbox", "was"] {
        op.shift_remove(k);
    }
    Value::Object(op)
}

/// The model document now: source.json with the committed structure operations after `from` applied.
pub fn current_document(source: &Value, structure: &[Value], from: u64) -> Value {
    crate::structure::document_with(source, &pending_ops(structure, from))
}

/// Whether there are committed operations after `from`; then the engine starts from the current
/// document compiled (a rule or label, or a subset a rule targets, may have changed), not model.json.
pub fn changes_model(structure: &[Value], from: u64) -> bool {
    !pending_ops(structure, from).is_empty()
}

/// The document and ledger a directory's commits stand on (8a.4): source.json and model.json's
/// ledger, with each committed version's operations applied in order. A version that added names
/// is compiled with the ledger before it, as its commit was, and its names extend the ledger, so
/// every id is the one the log and history use. None: no committed operations after source.json.
pub fn current_structure(dir: &Path, structure: &[Value]) -> Result<Option<(Value, Value)>, String> {
    current_structure_with(dir, structure, false)
}

/// The replay's result kept for the next start (Dec 26, roadmap item 3): a restart replays only
/// the structure versions committed after it. It counts only for the same source.json,
/// model.json and starting version, and the same operations through its version; otherwise, or
/// damaged, it is not used. Not in files.json: nothing is lost without it.
pub const STRUCTURE_CACHE: &str = "structure.cache.json";

fn structure_key(source: &[u8], model: &[u8], from: u64) -> String {
    format!("{from}-{:08x}-{:08x}", crate::integrity::crc(source), crate::integrity::crc(model))
}

fn ops_crc(pending: &[&Value]) -> String {
    format!("{:08x}", crate::integrity::crc(serde_json::to_string(pending).unwrap().as_bytes()))
}

/// current_structure; `save`: the caller opens the model to serve it, and keeps the result for the
/// next start.
pub fn current_structure_with(dir: &Path, structure: &[Value], save: bool) -> Result<Option<(Value, Value)>, String> {
    let from = structure_from(dir);
    if !changes_model(structure, from) {
        return Ok(None);
    }
    let raw = |name: &str| -> Result<Vec<u8>, String> { crate::integrity::read(&dir.join(name)) };
    let (source, model_bytes) = (raw("source.json")?, raw("model.json")?);
    let parse = |name: &str, b: &[u8]| -> Result<Value, String> { serde_json::from_slice(b).map_err(|e| format!("{}: {e}", dir.join(name).display())) };
    let pending: Vec<&Value> = structure.iter().map(|item| &item[0]).filter(|h| h["version"].as_u64().unwrap_or(0) > from).collect();
    let key = structure_key(&source, &model_bytes, from);
    let off = std::env::var("NIISA_NO_STRUCTURE_CACHE").is_ok_and(|v| v == "1");
    // the cache: through which version, and how many pending items that covers
    let kept = if off { None } else {
        crate::integrity::read_json(&dir.join(STRUCTURE_CACHE)).ok().and_then(|c| {
            let through = c["through"].as_u64()?;
            let n = pending.iter().take_while(|h| h["version"].as_u64().unwrap_or(0) <= through).count();
            (c["format"] == 1 && c["key"] == key.as_str() && n > 0 && c["ops"] == ops_crc(&pending[..n]).as_str())
                .then(|| (c["doc"].clone(), c["ledger"].clone(), through, n))
        })
    };
    let check = std::env::var("NIISA_CHECK_STRUCTURE_CACHE").is_ok_and(|v| v == "1");
    let (mut doc, mut ledger, mut i, was) = match kept {
        Some((d, l, through, n)) if !check => (d, l, n, through),
        other => {
            let full = (parse("source.json", &source)?, crate::compile::ledger::ledger_of(&parse("model.json", &model_bytes)?), 0, 0);
            if let Some((d, l, _, n)) = other {
                // NIISA_CHECK_STRUCTURE_CACHE=1: the cache must equal the replay to its version
                let (rd, rl) = replay(dir, full.0.clone(), full.1.clone(), &pending[..n])?;
                assert!(rd == d && rl == l, "NIISA_CHECK_STRUCTURE_CACHE: the kept structure differs from the replay");
            }
            full
        }
    };
    let rest = &pending[i..];
    if !rest.is_empty() {
        (doc, ledger) = replay(dir, doc, ledger, rest)?;
        i = pending.len();
    }
    let through = pending.last().and_then(|h| h["version"].as_u64()).unwrap_or(0);
    if save && !off && through > was && i == pending.len() {
        let c = json!({"format": 1, "key": key, "through": through, "ops": ops_crc(&pending), "doc": doc, "ledger": ledger});
        if let Err(e) = crate::integrity::write_json(&dir.join(STRUCTURE_CACHE), serde_json::to_vec(&c).unwrap()) {
            eprintln!("niisa: the structure replay was not kept for the next start: {e}");
        }
    }
    Ok(Some((doc, ledger)))
}

/// Structure versions applied to a document and ledger in order (current_structure).
fn replay(dir: &Path, mut doc: Value, mut ledger: Value, pending: &[&Value]) -> Result<(Value, Value), String> {
    let mut i = 0;
    while i < pending.len() {
        let version = pending[i]["version"].as_u64();
        let mut adds = false;
        let mut ops = Vec::new();
        while i < pending.len() && pending[i]["version"].as_u64() == version {
            let op = op_of(pending[i]);
            adds |= crate::structure::is_add_op(&op);
            ops.push(op);
            i += 1;
        }
        crate::structure::apply_all(&mut doc, &ops);
        // 8b.1: a rename keeps its id, so the ledger takes the new name
        ledger = crate::renames::Renames::of(&ops).ledger(&ledger);
        if adds {
            let model = crate::compile::parse_model_with(&doc, Some(&ledger)).map_err(|e| {
                format!("{}: the model with its committed structure changes (version {}) no longer compiles: {}", dir.display(), version.unwrap_or(0), e.problem)
            })?;
            ledger = crate::compile::ledger::ledger_of(&crate::compile::export_model(&model));
        }
    }
    Ok((doc, ledger))
}

/// The compiled model a directory's commits stand on (8a.3), when committed structure operations
/// changed it: the current document compiled with the current ledger (current_structure), as
/// (model.json text, api.json value, document). None: model.json and api.json as compiled.
pub fn current_model(dir: &Path, structure: &[Value]) -> Result<Option<(String, Value, Value)>, String> {
    let Some((doc, ledger)) = current_structure(dir, structure)? else { return Ok(None) };
    let model = crate::compile::parse_model_with(&doc, Some(&ledger))
        .map_err(|e| format!("{}: the model with its committed structure changes no longer compiles: {}", dir.display(), e.problem))?;
    Ok(Some((crate::compile::export_model(&model).to_string(), crate::compile::export_api(&model), doc)))
}

/// What a server needs of the model as committed structure changes left it: compiled once
/// (current_structure), the engine model and the meta built from the compiled model directly, as
/// a structure change in a sandbox builds them, not through the JSON text of model.json and
/// api.json; and the document. None: no committed structure changes.
pub struct Current {
    pub model: Model,
    pub meta: crate::meta::Meta,
    pub doc: Value,
}

pub fn current_parts(dir: &Path, structure: &[Value], save: bool) -> Result<Option<Current>, String> {
    let Some((doc, ledger)) = current_structure_with(dir, structure, save)? else { return Ok(None) };
    let compiled = crate::compile::parse_model_with(&doc, Some(&ledger))
        .map_err(|e| format!("{}: the model with its committed structure changes no longer compiles: {}", dir.display(), e.problem))?;
    let model = crate::compile::runtime_model(&compiled, &crate::compile::export_cubes(&compiled))?;
    let meta = crate::compile::meta_of(&compiled)?;
    Ok(Some(Current { model, meta, doc }))
}

/// The engine model of a directory as its commits left it (see current_parts), with the meta
/// and document when committed structure changes made them.
pub fn load_current(dir: &Path) -> Result<(Model, Option<(crate::meta::Meta, Value)>), String> {
    load_current_with(dir, false)
}

/// load_current; `save`: a server opening the model to write keeps the structure replay for the
/// next start (current_structure_with).
pub fn load_current_with(dir: &Path, save: bool) -> Result<(Model, Option<(crate::meta::Meta, Value)>), String> {
    let recovered = recover_with(dir, false)?;
    let (mut model, rest) = match current_parts(dir, &recovered.doc.structure, save)? {
        Some(c) => (c.model, Some((c.meta, c.doc))),
        None => (Model::load(&dir.join("model.json"))?, None),
    };
    // 8b.1: the renames committed since the document the data files were written with
    model.renames = crate::renames::Renames::of(&pending_ops(&recovered.doc.structure, structure_from(dir)));
    model.reshapes = std::sync::Arc::new(recovered.doc.reshape_list()?); // Dec 6: what was written in an older shape is read through these
    Ok((model, rest))
}

/// The engine model of a directory as its commits left it.
pub fn load_model(dir: &Path) -> Result<Model, String> {
    Ok(load_current(dir)?.0)
}

/// Commits in a directory not yet in its data files: (state version, records in the log). A
/// damaged state or log counts as one commit, so that nothing (a compile) takes the directory for
/// one without commits and starts it over.
pub fn pending_commits(dir: &Path) -> (u64, usize) {
    let path = dir.join(STATE);
    let (version, unread) = if path.exists() {
        match crate::integrity::read_json(&path) {
            Ok(v) => (v["version"].as_u64().unwrap_or(0), 0),
            Err(_) => (0, 1),
        }
    } else {
        (0, 0)
    };
    // A missing state or log too: the commits they held are not in the model's document.
    let unread = unread.max(usize::from(crate::manifest::missing(dir).map_or(true, |m| m.iter().any(|f| f == STATE || f == LOG))));
    let records = read_log(&dir.join(LOG)).map_or(1, |r| r.0.iter().filter(|r| r["kind"] == "commit").count());
    (version, records.max(unread))
}

/// A stored input value, as `Engine::parse_writes` makes it from the value's text.
fn stored_value(model: &Model, ci: usize, coord: &[u32], new: Option<&Dec>) -> Result<i64, String> {
    let Some(d) = new else { return Ok(0) };
    let t = model.cell_type(ci, coord);
    // A value at the cell's scale (every committed one): its digits, without text (fix 3).
    if d.exp == -(t.scale as i64) {
        use num_traits::ToPrimitive;
        if let Some(v) = d.coef.to_i128().and_then(|v| v.checked_mul(crate::num::pow10(t.store_scale() - t.scale))).and_then(|v| i64::try_from(v).ok()) {
            return Ok(v);
        }
    }
    let v = crate::num::parse_scaled(&d.plain(), t.scale)? * crate::num::pow10(t.store_scale() - t.scale);
    i64::try_from(v).map_err(|_| format!("log value {} too large for {}", d.plain(), model.names(ci, coord)))
}

/// The numeric input cells the records set, per cube, in record order (later wins), as stored
type Overrides = (Vec<Vec<(Vec<u32>, i64)>>, Vec<Vec<(Vec<u32>, Option<String>)>>);

/// The numeric input cells the records set, per cube, in record order (later wins), as stored
/// values; and the text cells they set (None: cleared).
pub fn overrides(dir: &Path, model: &Model, records: &[Value]) -> Result<Overrides, String> {
    let cube_of = |c: Option<u64>| c.filter(|&c| (c as usize) < model.cubes.len()).map(|c| c as usize).ok_or("bad cube in the log");
    let mut all: Vec<(usize, Vec<u32>, Option<In>)> = Vec::new();
    let mut converted: std::collections::HashSet<(usize, Vec<u32>)> = std::collections::HashSet::new();
    for rec in records.iter().filter(|r| r["kind"] == "commit") {
        let written = rec["v"].as_u64().unwrap_or(0);
        for e in rec["entries"].as_array().ok_or("commit record without entries")? {
            let cube = cube_of(e[0].as_u64())?;
            // Dec 6: written in the cube's shape at the record's version
            let Some(key) = reshaped(model, cube, written, coord_from(&e[1])?).map(|c| (cube, c)) else { continue };
            if e[2][2] == json!(crate::api::RETYPED) {
                converted.insert(key.clone()); // 8b.2: its type changed, so the other store's value goes
            }
            all.push((key.0, key.1, opt_in_from(&e[2][4])?));
        }
        retyped_and_loads(dir, model, rec, &mut all)?;
    }
    finish_overrides(model, all, converted)
}

/// A cell of cube `cube` written at version `written`, in the cube's shape now (Dec 6); None:
/// a later reshape left it nowhere to go.
pub fn reshaped(model: &Model, cube: usize, written: u64, coord: Vec<u32>) -> Option<Vec<u32>> {
    let steps = crate::structure::reshapes_after(&model.reshapes, cube, written);
    if steps.is_empty() {
        return Some(coord);
    }
    crate::structure::reshape_forward(&steps, &coord)
}

/// A commit record's same-value writes at a new type (8b.2) and its loads' cells, in that order.
fn retyped_and_loads(dir: &Path, model: &Model, rec: &Value, all: &mut Vec<(usize, Vec<u32>, Option<In>)>) -> Result<(), String> {
    let cube_of = |c: Option<u64>| c.filter(|&c| (c as usize) < model.cubes.len()).map(|c| c as usize).ok_or("bad cube in the log");
    let written = rec["v"].as_u64().unwrap_or(0);
    for e in rec.get("retyped").and_then(|r| r.as_array()).into_iter().flatten() {
        let cube = cube_of(e[0].as_u64())?;
        if let Some(coord) = reshaped(model, cube, written, coord_from(&e[1])?) {
            all.push((cube, coord, opt_in_from(&e[2])?)); // 8b.2: kept, at its new type
        }
    }
    for desc in rec.get("loads").and_then(|l| l.as_array()).into_iter().flatten() {
        let h = crate::loadhist::LoadHist::open(dir, desc)?.reshaped(&model.reshapes);
        load_cells(model, &h, all)?;
    }
    Ok(())
}

fn load_cells(model: &Model, h: &crate::loadhist::LoadHist, all: &mut Vec<(usize, Vec<u32>, Option<In>)>) -> Result<(), String> {
    let ci = Some(h.cube).filter(|&c| c < model.cubes.len()).ok_or("bad cube in the log")?;
    let coords = h.coords_of(&(0..h.len()).collect::<Vec<_>>())?;
    for (coord, (_, new)) in coords.into_iter().zip(h.entries()?) {
        if let Some(coord) = coord {
            all.push((ci, coord, new));
        }
    }
    Ok(())
}

/// overrides from what the server holds (checkpoint_from): the commits after state.json's
/// version are the history entries after it, typed, in version order; the light records add their
/// same-value writes at a new type, and the loads after it their cells. The same result as
/// overrides on the full records.
fn overrides_from(model: &Model, records: &[Value], history: &crate::api::Ordered<Vec<HistEntry>>,
                  loads: &[crate::loadhist::LoadHist], after: u64) -> Result<Overrides, String> {
    // Per version: the entries (in history order), then the record's retyped writes and loads.
    let mut by_version: std::collections::BTreeMap<u64, Vec<(usize, Vec<u32>, Option<In>)>> = Default::default();
    let mut converted: std::collections::HashSet<(usize, Vec<u32>)> = std::collections::HashSet::new();
    for (k, list) in history.iter() {
        for e in list.iter().filter(|e| e.version > after) {
            if e.op_id == json!(crate::api::RETYPED) {
                converted.insert(k.clone());
            }
            by_version.entry(e.version).or_default().push((k.0, k.1.clone(), e.new.clone()));
        }
    }
    let mut tail: std::collections::BTreeMap<u64, Vec<(usize, Vec<u32>, Option<In>)>> = Default::default();
    for rec in records.iter().filter(|r| r["kind"] == "commit") {
        let v = rec["v"].as_u64().ok_or("commit record without a version")?;
        let mut list = Vec::new();
        for e in rec.get("retyped").and_then(|r| r.as_array()).into_iter().flatten() {
            let ci = e[0].as_u64().filter(|&c| (c as usize) < model.cubes.len()).ok_or("bad cube in the log")? as usize;
            if let Some(coord) = reshaped(model, ci, v, coord_from(&e[1])?) {
                list.push((ci, coord, opt_in_from(&e[2])?));
            }
        }
        tail.entry(v).or_default().extend(list);
    }
    for h in loads.iter().filter(|h| h.version > after) {
        load_cells(model, h, tail.entry(h.version).or_default())?;
    }
    let mut all = Vec::new();
    let versions: std::collections::BTreeSet<u64> = by_version.keys().chain(tail.keys()).copied().collect();
    for v in versions {
        all.extend(by_version.remove(&v).unwrap_or_default());
        all.extend(tail.remove(&v).unwrap_or_default());
    }
    finish_overrides(model, all, converted)
}

/// Each cell's last value only (an earlier one may not fit a type a later commit changed,
/// 8b.2), as stored numbers and texts per cube.
fn finish_overrides(model: &Model, all: Vec<(usize, Vec<u32>, Option<In>)>, converted: std::collections::HashSet<(usize, Vec<u32>)>) -> Result<Overrides, String> {
    let mut out = vec![Vec::new(); model.cubes.len()];
    let mut text = vec![Vec::new(); model.cubes.len()];
    let mut put = |ci: usize, coord: Vec<u32>, new: Option<In>| -> Result<(), String> {
        if coord.len() != model.ndims(ci) || coord.iter().enumerate().any(|(p, &x)| x as usize >= model.dim(ci, p).n()) {
            return Err(format!("the log names a cell outside cube {}", model.cubes[ci].name));
        }
        if model.cell_type(ci, &coord).text {
            let s = match new {
                None => None,
                Some(In::Text(id)) => Some(crate::text::get(id).to_string()),
                Some(In::Num(_)) => return Err(format!("the log writes a number to text cell {}", model.names(ci, &coord))),
            };
            text[ci].push((coord, s));
            return Ok(());
        }
        let new = match new {
            None => None,
            Some(In::Num(d)) => Some(d),
            Some(In::Text(_)) => return Err(format!("the log writes text to number cell {}", model.names(ci, &coord))),
        };
        let v = stored_value(model, ci, &coord, new.as_ref())?;
        out[ci].push((coord, v));
        Ok(())
    };
    // The last entry of each cell: entries sorted by cell (stably, so later stays later) and the
    // last of each run kept, rather than a hash map of cloned coordinates (fix 3).
    let mut order: Vec<usize> = (0..all.len()).collect();
    {
        use rayon::prelude::*;
        order.par_sort_by(|&a, &b| (all[a].0, &all[a].1).cmp(&(all[b].0, &all[b].1)));
    }
    let mut is_last = vec![false; all.len()];
    for (k, &i) in order.iter().enumerate() {
        is_last[i] = order.get(k + 1).is_none_or(|&j| (all[j].0, &all[j].1) != (all[i].0, &all[i].1));
    }
    let (mut old_numbers, mut old_texts) = (Vec::new(), Vec::new());
    for (i, (ci, coord, new)) in all.into_iter().enumerate() {
        if is_last[i] {
            match converted.contains(&(ci, coord.clone())).then(|| model.cell_type(ci, &coord).text) {
                Some(true) => old_numbers.push((ci, coord.clone())), // a number's old stored value
                Some(false) => old_texts.push((ci, coord.clone())),  // a text's old value
                None => {}
            }
            put(ci, coord, new)?;
        }
    }
    drop(put);
    for (ci, coord) in old_numbers {
        out[ci].push((coord, 0));
    }
    for (ci, coord) in old_texts {
        text[ci].push((coord, None));
    }
    Ok((out, text))
}

/// Cell writes the commit records hold (each counted, repeats too): the recovery's cells replayed.
pub fn logged_cells(dir: &Path, records: &[Value]) -> usize {
    records.iter().filter(|r| r["kind"] == "commit").map(|rec| {
        rec["entries"].as_array().map_or(0, |e| e.len())
            + rec.get("loads").and_then(|l| l.as_array()).into_iter().flatten()
                .filter_map(|d| crate::loadhist::LoadHist::open(dir, d).ok().and_then(|h| h.entries().ok()).map(|e| e.len())).sum::<usize>()
    }).sum()
}

/// Apply text changes to a cube's `<Cube>.text`, its text segments folded in (segments.rs).
pub fn merge_into_text(dir: &Path, model: &Model, ci: usize, changes: &[(Vec<u32>, Option<String>)]) -> Result<(), String> {
    let stem = model.file_stem(ci);
    let (mut cells, through) = crate::text::read_cube(dir, &stem, crate::segments::confirmed(dir), (&model.reshapes, ci))?;
    for (k, v) in changes {
        match v {
            Some(s) if !s.is_empty() => cells.insert(k.clone(), s.clone()),
            _ => cells.remove(k),
        };
    }
    crate::text::write_base(dir, &stem, &cells, through, (&model.reshapes, ci))
}

/// Fold the log into the data files and state.json, then empty the log. The caller holds the
/// directory's lock.
pub fn checkpoint_dir(dir: &Path, model: &Model) -> Result<Value, String> {
    checkpoint_with(dir, model, None, &|| false)
}

/// What a running server holds that a checkpoint needs: its history since the last checkpoint
/// (typed) and its loads' history files.
pub struct Held<'a> {
    pub history: &'a crate::api::Ordered<Vec<HistEntry>>,
    pub loads: &'a [crate::loadhist::LoadHist],
    /// The oldest version an open sandbox stands on: history after it stays (a refresh reads it).
    pub keep_after: u64,
}

/// Dec 8 (the user: "We cannot grow disk size with old commits forever"): history older than this
/// many days is dropped at a checkpoint, so a commit older than that can no longer be undone, nor
/// the model restored to before it. 90 days is a hard limit: NIISA_HISTORY_DAYS can only shorten
/// it (tests). Activity keeps every commit's entry.
pub const HISTORY_DAYS: f64 = 90.0;

pub fn history_days() -> f64 {
    std::env::var("NIISA_HISTORY_DAYS").ok().and_then(|v| v.parse::<f64>().ok()).filter(|d| *d >= 0.0).map_or(HISTORY_DAYS, |d| d.min(HISTORY_DAYS))
}

/// The newest version older than the cutoff, from commit times (they only grow), at most
/// `keep_after`: None when no history beyond `floor` is due to go.
pub fn history_cut(times: impl Iterator<Item = (u64, String)>, floor: u64, keep_after: u64) -> Option<u64> {
    let cutoff = crate::log::iso_ago(history_days() * 86_400.0);
    times.filter(|(_, ts)| *ts < cutoff).map(|(v, _)| v).max().map(|v| v.min(keep_after)).filter(|v| *v > floor)
}

/// At a checkpoint (after its history files are named): drop from the state what history files,
/// load files and set-asides hold versions up to the cut only, counting their cells for Activity.
/// The files go after state.json no longer names them (prune_files).
fn prune_history(dir: &Path, doc: &mut Doc, keep_after: u64) -> Result<Option<(u64, Vec<String>, Vec<u64>)>, String> {
    let times = doc.commits.iter().filter_map(|(v, c)| Some((v.parse::<u64>().ok()?, c["ts"].as_str()?.to_string())));
    let Some(cut) = history_cut(times, doc.history_floor, keep_after.min(doc.version)) else { return Ok(None) };
    let mut counts: std::collections::BTreeMap<(u64, u64, bool), u64> = Default::default();
    let mut files = Vec::new();
    let mut kept = Vec::new();
    for desc in std::mem::take(&mut doc.loads) {
        let history = desc["kind"] == "history";
        let last = if history { desc["to"].as_u64() } else { desc["v"].as_u64() }.unwrap_or(u64::MAX);
        if last > cut {
            kept.push(desc);
            continue;
        }
        let cube = desc["cube"].as_u64().unwrap_or(0);
        if history {
            let h = crate::loadhist::LoadHist::open(dir, &desc)?;
            for i in 0..h.len() {
                *counts.entry((h.version_at(i), cube, h.text_at(i))).or_default() += 1;
            }
        } else {
            *counts.entry((last, cube, false)).or_default() += desc["cells"].as_u64().unwrap_or(0);
        }
        files.extend(desc["file"].as_str().map(str::to_string));
    }
    doc.loads = kept;
    doc.dropped.extend(counts.into_iter().map(|((v, c, t), n)| json!([v, c, t, n])));
    doc.history_floor = cut;
    let asides = std::fs::read_dir(dir.join("aside")).into_iter().flatten().flatten()
        .filter_map(|e| e.file_name().to_str()?.strip_suffix(".json")?.parse::<u64>().ok())
        .filter(|v| *v <= cut).collect();
    Ok(Some((cut, files, asides)))
}

/// state.json's dropped counts, [version, cube, text, cells] each.
fn dropped_from(v: &Value) -> Vec<(u64, usize, bool, usize)> {
    v.as_array().into_iter().flatten().filter_map(|d| Some((d[0].as_u64()?, d[1].as_u64()? as usize, d[2].as_bool()?, d[3].as_u64()? as usize))).collect()
}

/// The files of a version's set-asides in aside/, the description last.
fn aside_files(dir: &Path, v: u64) -> Vec<String> {
    let json_name = format!("{v}.json");
    let doc: Value = std::fs::read(dir.join("aside").join(&json_name)).ok().and_then(|b| serde_json::from_slice(&b).ok()).unwrap_or(Value::Null);
    let mut out: Vec<String> = doc["asides"].as_array().into_iter().flatten()
        .flat_map(|a| ["at_drop", "before"].into_iter().filter_map(|k| a[k].as_str().map(String::from))).collect();
    out.push(json_name);
    out
}

/// The dropped files themselves, once state.json no longer names them (a crash before this
/// leaves files nothing reads). Bytes freed.
fn prune_files(dir: &Path, files: &[String], asides: &[u64]) -> u64 {
    let mut freed = 0;
    let mut gone = |p: PathBuf| {
        if let Ok(m) = std::fs::metadata(&p) {
            if std::fs::remove_file(&p).is_ok() {
                freed += m.len();
            }
        }
    };
    for f in files {
        gone(dir.join(f));
    }
    for v in asides {
        for f in aside_files(dir, *v) {
            gone(dir.join("aside").join(f));
        }
    }
    let _ = sync_dir(&dir.join("loads"));
    let _ = sync_dir(&dir.join("aside"));
    freed
}

/// checkpoint_dir from what the server holds (Nov 27, the scale test): the log is read without
/// its cells' entries, and the cells and history come from memory, typed, rather than from the
/// log as JSON (at 175,000 products 6.7 of a checkpoint's 7.7 s, and gigabytes at full size).
/// The same files as checkpoint_dir; NIISA_CHECKPOINT_VERIFY=1 works both out and compares them.
pub fn checkpoint_from(dir: &Path, model: &Model, held: Held) -> Result<Value, String> {
    checkpoint_with(dir, model, Some(held), &|| false)
}

/// A checkpoint that gave way to a write (the user, Dec 29: checkpoints give way to writes). Not
/// a failure: nothing it wrote is named by state.json (the next checkpoint's `segments::tidy`
/// removes its segments), the log still holds every commit, and it is made again at the next
/// quiet moment.
pub const GAVE_WAY: &str = "gave way to a write";

/// As `checkpoint_from`; `give_way` is asked between its steps up to its history files, and when
/// it says so the checkpoint stops there with `GAVE_WAY`. From the history files on it finishes.
pub fn checkpoint_giving_way(dir: &Path, model: &Model, held: Held, give_way: &dyn Fn() -> bool) -> Result<Value, String> {
    if std::env::var("NIISA_TEST_SLOW_CHECKPOINT").is_ok() {
        // tests: a checkpoint that takes 1.5 s, and gives way during it as it would between steps
        for _ in 0..30 {
            std::thread::sleep(std::time::Duration::from_millis(50));
            if give_way() {
                crate::log::event(crate::log::Level::Debug, "checkpoint_gave_way", json!({"after_seconds": "test pause"}));
                return Err(GAVE_WAY.to_string());
            }
        }
    }
    checkpoint_with(dir, model, Some(held), give_way)
}

/// History entries as JSON, per cube and coordinate in order (for the comparison).
fn history_json(by_cube: &std::collections::BTreeMap<usize, Vec<(Vec<u32>, HistEntry)>>) -> Value {
    json!(by_cube.iter().map(|(c, cells)| {
        let mut list: Vec<Value> = cells.iter().map(|(k, e)| json!([k, e.version, e.sandbox, e.op_id, v_json(e.old.clone()), opt_in_json(e.new.as_ref())])).collect();
        list.sort_by_key(|v| v.to_string());
        json!([c, list])
    }).collect::<Vec<_>>())
}

fn history_by_cube_doc(doc: &Doc) -> Result<std::collections::BTreeMap<usize, Vec<(Vec<u32>, HistEntry)>>, String> {
    let mut by_cube: std::collections::BTreeMap<usize, Vec<(Vec<u32>, HistEntry)>> = Default::default();
    for item in doc.history.values() {
        let (cube, coord) = (item[0].as_u64().ok_or("bad history")? as usize, coord_from(&item[1])?);
        for e in item[2].as_array().ok_or("bad history")? {
            by_cube.entry(cube).or_default().push((coord.clone(), hist_entry_from(e)?));
        }
    }
    Ok(by_cube)
}

fn history_by_cube_held(history: &crate::api::Ordered<Vec<HistEntry>>) -> std::collections::BTreeMap<usize, Vec<(Vec<u32>, HistEntry)>> {
    let mut by_cube: std::collections::BTreeMap<usize, Vec<(Vec<u32>, HistEntry)>> = Default::default();
    for (k, list) in history.iter() {
        for e in list {
            by_cube.entry(k.0).or_default().push((k.1.clone(), e.clone()));
        }
    }
    by_cube
}

fn trunc(v: &Value, n: usize) -> String {
    v.to_string().chars().take(n).collect()
}

fn sorted_overrides(o: &Overrides) -> Value {
    let mut nums: Vec<Value> = o.0.iter().enumerate().flat_map(|(c, l)| l.iter().map(move |(k, v)| json!([c, k, v.to_string()]))).collect();
    let mut texts: Vec<Value> = o.1.iter().enumerate().flat_map(|(c, l)| l.iter().map(move |(k, v)| json!([c, k, v]))).collect();
    nums.sort_by_key(|v| v.to_string());
    texts.sort_by_key(|v| v.to_string());
    json!([nums, texts])
}

fn checkpoint_with(dir: &Path, model: &Model, held: Option<Held>, give_way: &dyn Fn() -> bool) -> Result<Value, String> {
    let start = std::time::Instant::now();
    let yielded = || -> Result<(), String> {
        if give_way() {
            crate::log::event(crate::log::Level::Debug, "checkpoint_gave_way", json!({"after_seconds": start.elapsed().as_secs_f64()}));
            return Err(GAVE_WAY.to_string());
        }
        Ok(())
    };
    // Seconds since the start at the end of each phase, reported (as load_data's load_phases).
    let mut phases: Vec<(&str, f64)> = Vec::new();
    let mark = |name: &'static str, phases: &mut Vec<(&str, f64)>| phases.push((name, start.elapsed().as_secs_f64()));
    let mut rec = match &held {
        None => recover(dir)?,
        Some(_) => recover_light(dir, true, true)?,
    };
    mark("recovered", &mut phases);
    yielded()?;
    let (cells, text) = match &held {
        None => overrides(dir, model, &rec.records)?,
        Some(h) => overrides_from(model, &rec.records, h.history, h.loads, rec.state_version)?,
    };
    mark("overrides", &mut phases);
    yielded()?;
    // History per cube: the state's (and the log's, read in full) or the server's, typed.
    let by_cube = match &held {
        None => history_by_cube_doc(&rec.doc)?,
        Some(h) => history_by_cube_held(h.history),
    };
    mark("history_list", &mut phases);
    if held.is_some() && std::env::var("NIISA_CHECKPOINT_VERIFY").is_ok_and(|v| v == "1") {
        // A difference stops the server (exit 97), so no test can pass over it.
        let fail = |e: String| -> ! {
            eprintln!("NIISA_CHECKPOINT_VERIFY: {e}");
            std::process::exit(97)
        };
        // Tests: the same cells, history and state as from the log in full.
        let full = recover(dir).unwrap_or_else(|e| fail(e));
        let want = overrides(dir, model, &full.records).unwrap_or_else(|e| fail(e));
        if sorted_overrides(&want) != sorted_overrides(&(cells.clone(), text.clone())) {
            fail(format!("checkpoint from memory: the cells differ from the log's: {} against {}",
                               trunc(&sorted_overrides(&(cells.clone(), text.clone())), 600), trunc(&sorted_overrides(&want), 600)));
        }
        let (a, b) = (history_json(&history_by_cube_doc(&full.doc).unwrap_or_else(|e| fail(e))), history_json(&by_cube));
        if a != b {
            fail(format!("checkpoint from memory: the history differs from the log's: {} against {}",
                               trunc(&b, 600), trunc(&a, 600)));
        }
        let (mut d1, mut d2) = (full.doc.to_state(&full.hash), rec.doc.to_state(&rec.hash));
        d1["history"] = json!({});
        d2["history"] = json!({});
        if d1 != d2 {
            fail("checkpoint from memory: the state differs from the log's".into());
        }
    }
    // Fix 2 (Nov 28): each changed cube gets a segment of the cells changed since the last
    // checkpoint, numbered by this version, rather than a rewrite of its whole file
    // (segments.rs); now and then a cube's segments fold into its base.
    let seq = rec.doc.version;
    yielded()?;
    crate::segments::tidy(dir)?; // a checkpoint that stopped before state.json left these
    let mut cubes = Vec::new();
    let mut folded = Vec::new();
    for (ci, list) in text.iter().enumerate() {
        if !list.is_empty() {
            if crate::text::write_segment(dir, &model.file_stem(ci), seq, list, (&model.reshapes, ci))? {
                folded.push(format!("{}.text", model.cubes[ci].name));
            }
            cubes.push(format!("{}.text", model.cubes[ci].name));
        }
    }
    mark("text", &mut phases);
    for (ci, list) in cells.iter().enumerate() {
        if list.is_empty() {
            continue;
        }
        yielded()?;
        let nd = model.ndims(ci);
        let packer = Packer::new(&(0..nd).map(|p| model.dim(ci, p).n()).collect::<Vec<_>>());
        let changes: Vec<(u128, i64)> = list.iter().map(|(c, v)| (u128::pack(&packer, c), *v)).collect();
        if crate::load::write_segment(dir, model, ci, &packer, seq, changes)? {
            folded.push(model.cubes[ci].name.clone());
        }
        cubes.push(model.cubes[ci].name.clone());
        crash_point("checkpoint-bin");
    }
    mark("cubes", &mut phases);
    yielded()?; // the last place to give way: from the history files on, it finishes
    sync_dir(dir)?;
    // History to disk (Nov 27): the commits' history goes into one file per cube, written and
    // synced before state.json names it; state.json keeps none. A model whose state.json still
    // holds history (written before this) moves it out here, at its first checkpoint.
    let history_files = history_to_files(dir, &mut rec.doc, by_cube)?;
    mark("history", &mut phases);
    let pruned = prune_history(dir, &mut rec.doc, held.as_ref().map_or(u64::MAX, |h| h.keep_after))?;
    crash_point("checkpoint-history");
    let going: std::collections::BTreeSet<String> = pruned.iter().flat_map(|(_, _, asides)| asides).flat_map(|v| aside_files(dir, *v)).map(|f| format!("aside/{f}")).collect();
    if rec.listed {
        crate::manifest::update(dir, &going)?;
    } else {
        crate::manifest::start(dir, dir.join(STATE).exists())?;
    }
    crash_point("checkpoint-files");
    let state = state_bytes(dir, crate::manifest::marked(rec.doc.to_state(&rec.hash)))?;
    let state_len = state.len();
    crate::integrity::write_json(&dir.join(STATE), state)?;
    mark("state", &mut phases);
    crash_point("checkpoint-state");
    let log = dir.join(LOG);
    if log.exists() {
        let f = OpenOptions::new().write(true).open(&log).map_err(|e| format!("{}: {e}", log.display()))?;
        f.set_len(0).and_then(|_| f.sync_all()).map_err(|e| format!("{}: {e}", log.display()))?;
    }
    // what this checkpoint wrote and dropped at once (all of it older than the cutoff) is not adopted
    let history_files: Vec<Value> = history_files.into_iter()
        .filter(|d| !pruned.as_ref().is_some_and(|p| p.1.iter().any(|f| d["file"].as_str() == Some(f.as_str())))).collect();
    let dropped = pruned.map(|(cut, files, asides)| {
        let freed = prune_files(dir, &files, &asides);
        json!({"floor": cut, "files": files, "asides": asides, "bytes_freed": freed, "days": history_days(),
               "dropped": rec.doc.dropped})
    });
    mark("prune", &mut phases);
    Ok(json!({"version": rec.doc.version, "history_dropped": dropped, "commits_folded": rec.records.iter().filter(|r| r["kind"] == "commit").count(),
              "cubes_rewritten": cubes, "cubes_folded": folded, "history_files": history_files, "state_bytes": state_len,
              "phases": phases.iter().map(|(n, t)| json!([n, (t * 1000.0).round() / 1000.0])).collect::<Vec<_>>(),
              "seconds": start.elapsed().as_secs_f64()}))
}

/// Write the state's history to history files (one per cube), list them with the loads and
/// empty the state's history; the files' descriptions.
fn history_to_files(dir: &Path, doc: &mut Doc, by_cube: std::collections::BTreeMap<usize, Vec<(Vec<u32>, HistEntry)>>) -> Result<Vec<Value>, String> {
    let mut files = Vec::new();
    for (cube, mut cells) in by_cube {
        let nd = cells[0].0.len();
        files.push(crate::loadhist::LoadHist::write_history(dir, doc.version, cube, nd, &mut cells)?);
    }
    doc.loads.extend(files.iter().cloned());
    doc.history.clear();
    Ok(files)
}

pub(crate) fn hist_entry_from(e: &Value) -> Result<HistEntry, String> {
    Ok(HistEntry {
        version: e[0].as_u64().ok_or("bad history version")?,
        sandbox: e[1].as_str().ok_or("bad history sandbox")?.to_string(),
        op_id: e[2].clone(),
        old: v_from(&e[3])?,
        new: opt_in_from(&e[4])?,
    })
}

/// Report a checkpoint on stderr and in the server log.
pub fn log_checkpoint(result: Result<Value, String>) {
    match result {
        Ok(r) => {
            eprintln!("niisa: checkpoint {r}");
            crate::log::event(crate::log::Level::Info, "checkpoint", r);
        }
        Err(e) => {
            eprintln!("niisa: checkpoint failed (will retry; the log is intact): {e}");
            crate::log::event(crate::log::Level::Warn, "checkpoint_failed", json!({"problem": e}));
        }
    }
}

// ----- the writer -------------------------------------------------------------------------------

/// The log writer of a durable server.
pub struct Persist {
    dir: PathBuf,
    log: File,
    bytes: u64,
    threshold: u64,
    /// Sandbox numbers below this are reserved in the log.
    reserved: u64,
    _lock: File,
}

impl Persist {
    /// Open a directory's log for appending, dropping an unfinished last record. `lock` is the
    /// directory's lock, taken before `recovered` was read.
    pub fn open(dir: &Path, recovered: &Recovered, lock: File) -> Result<Persist, String> {
        let path = dir.join(LOG);
        let log = OpenOptions::new().create(true).append(true).open(&path).map_err(|e| format!("{}: {e}", path.display()))?;
        if !recovered.listed || !crate::manifest::complete(dir) {
            // The log, the list, state.json, then the list saying there is a state.json: a stop
            // between any two leaves nothing that looks missing.
            sync_dir(dir)?;
            crate::manifest::start(dir, false)?;
            crash_point("open-listed");
            let state = if dir.join(STATE).exists() { crate::integrity::read_json(&dir.join(STATE))? } else { recovered.doc.to_state(&recovered.hash) };
            crate::integrity::write_json(&dir.join(STATE), serde_json::to_vec(&crate::manifest::marked(state)).map_err(|e| e.to_string())?)?;
            crash_point("open-state");
            crate::manifest::start(dir, true)?;
        }
        if recovered.log_len > recovered.log_good {
            eprintln!("niisa: dropping an unfinished commit at the end of {} (never acknowledged)", path.display());
            log.set_len(recovered.log_good).and_then(|_| log.sync_all()).map_err(|e| format!("{}: {e}", path.display()))?;
        }
        sync_dir(dir)?;
        let threshold = std::env::var("NIISA_CHECKPOINT_BYTES").ok().and_then(|v| v.parse().ok()).unwrap_or(CHECKPOINT_BYTES);
        Ok(Persist { dir: dir.to_path_buf(), log, bytes: recovered.log_good, threshold, reserved: recovered.doc.next, _lock: lock })
    }

    /// Append a record and sync it to disk.
    pub fn append(&mut self, rec: &Value) -> Result<(), String> {
        let body = rec.to_string();
        let line = format!("{body}\t{:08x}\n", crc32(body.as_bytes()));
        if crash_due("log-partial") {
            // A crash part way through writing the record.
            let half = &line.as_bytes()[..line.len() / 2];
            let _ = self.log.write_all(half).and_then(|_| self.log.sync_data());
            crash("log-partial");
        }
        let before = self.log.metadata().map_err(|e| format!("commit log: {e}"))?.len();
        let full = std::env::var("NIISA_TEST_DISK_FULL").is_ok_and(|f| Path::new(&f).exists()); // tests: while that file is there, the disk takes half a record
        let written = if full {
            self.log.write_all(&line.as_bytes()[..line.len() / 2]).and(Err(std::io::Error::other("No space left on device (a test)")))
        } else {
            self.log.write_all(line.as_bytes()).and_then(|_| self.log.sync_data())
        };
        if let Err(e) = written {
            // A full disk may take part of the record, or all of it and not the sync: the log goes
            // back to its last acknowledged commit, so this one is not found there later.
            return Err(match self.log.set_len(before).and_then(|_| self.log.sync_all()) {
                Ok(()) => format!("commit log: {e}"),
                Err(e2) => format!("commit log: {e}; and its unfinished end could not be taken off ({e2})"),
            });
        }
        self.bytes += line.len() as u64;
        crash_point("after-log");
        Ok(())
    }

    /// Sandbox numbers below this are reserved in the log.
    pub fn reserved(&self) -> u64 {
        self.reserved
    }

    /// Make sure sandbox number `next` is reserved in the log.
    pub fn reserve(&mut self, next: u64) -> Result<(), String> {
        if next < self.reserved {
            return Ok(());
        }
        let upto = next + ID_BLOCK;
        self.append(&json!({"kind": "ids", "next": upto}))?;
        self.reserved = upto;
        Ok(())
    }

    /// Count bytes written beside the log (a load's history file) towards the next checkpoint.
    pub fn count(&mut self, bytes: u64) {
        self.bytes += bytes;
    }

    pub fn dir(&self) -> &Path {
        &self.dir
    }

    pub fn due(&self) -> bool {
        self.bytes >= self.threshold
    }

    /// The log has grown to four times its checkpoint size: a checkpoint no longer gives way
    /// (a server that never goes quiet still checkpoints).
    pub fn overdue(&self) -> bool {
        self.bytes >= self.threshold.saturating_mul(4)
    }

    /// A checkpoint written beside other calls (Api::checkpoint_beside): the log starts its count again.
    pub fn checkpoint_done(&mut self) {
        self.bytes = 0;
    }

    pub fn checkpoint(&mut self, model: &Model, held: Held) -> Result<Value, String> {
        let report = checkpoint_from(&self.dir, model, held)?;
        self.bytes = 0;
        Ok(report)
    }
}

/// How a panic that `fatal` raised begins.
pub const NOT_SAVED: &str = "the change could not be saved: ";

/// A commit that could not be saved after it changed the model: memory is ahead of disk, and
/// nothing was acknowledged. A panic, so the model is not served again as it is: its call marks it
/// broken (server.rs `one`) and the hub opens it again as its last commit left it, the other
/// models untouched (the user, Dec 20; before, the whole server stopped). Raised in the hub's own
/// work, the server still stops (hub.rs `ExitOnPanic`).
pub fn fatal(e: String) -> ! {
    crate::log::event(crate::log::Level::Error, "not_saved", json!({"problem": e}));
    panic!("{NOT_SAVED}{e}")
}

// ----- the API's side -------------------------------------------------------------------------

use crate::api::{Api, CellKey, HistEntry, In, Pattern, V};

pub(crate) fn v_json(v: Option<V>) -> Value {
    match v {
        None => Value::Null,
        Some(V::Fixed(n, s)) => json!(["fixed", n.to_string(), s]),
        Some(V::Float(f)) => json!(["float", f.to_bits().to_string()]),
        Some(V::Text(id)) => json!(["text", &*crate::text::get(id)]),
    }
}

pub(crate) fn v_from(v: &Value) -> Result<Option<V>, String> {
    let bad = || format!("bad value in the log: {v}");
    if v.is_null() {
        return Ok(None);
    }
    match v[0].as_str() {
        Some("fixed") => Ok(Some(V::Fixed(
            v[1].as_str().and_then(|n| n.parse().ok()).ok_or_else(bad)?,
            v[2].as_u64().and_then(|s| u32::try_from(s).ok()).ok_or_else(bad)?,
        ))),
        Some("float") => Ok(Some(V::Float(f64::from_bits(v[1].as_str().and_then(|b| b.parse().ok()).ok_or_else(bad)?)))),
        Some("text") => Ok(Some(V::Text(crate::text::intern(v[1].as_str().ok_or_else(bad)?)))),
        _ => Err(bad()),
    }
}

pub(crate) fn pattern_json(p: &Pattern) -> Value {
    json!({"shares": p.shares.iter().map(|(c, d)| json!([c, dec_json(d)])).collect::<Vec<_>>(),
           "version": p.version, "method": p.method, "op_id": p.op_id, "shape_from": p.shape_from})
}

pub(crate) fn pattern_from(v: &Value) -> Result<Pattern, String> {
    let shares = v["shares"]
        .as_array()
        .ok_or("bad pattern in the log")?
        .iter()
        .map(|s| Ok((coord_from(&s[0])?, dec_from(&s[1])?)))
        .collect::<Result<Vec<_>, String>>()?;
    Ok(Pattern {
        shares,
        version: v["version"].as_u64(),
        method: v["method"].clone(),
        op_id: v["op_id"].clone(),
        shape_from: Some(v["shape_from"].clone()).filter(|s| !s.is_null()),
    })
}

impl<K: Key> Api<K> {
    /// The log record of a commit: the cells it changed (as their history entries) and the
    /// spread patterns it recorded.
    pub(crate) fn commit_record<'a>(
        &self,
        version: u64,
        entries: impl Iterator<Item = (&'a CellKey, &'a HistEntry)>,
        patterns: impl Iterator<Item = (&'a CellKey, &'a Pattern)>,
    ) -> Value {
        let entries: Vec<Value> = entries
            .map(|(k, e)| json!([k.0, k.1, [e.version, e.sandbox, e.op_id, v_json(e.old), opt_in_json(e.new.as_ref())]]))
            .collect();
        let patterns: Vec<Value> = patterns.map(|(k, p)| json!([k.0, k.1, pattern_json(p)])).collect();
        json!({"kind": "commit", "v": version, "next": self.next, "entries": entries, "patterns": patterns,
               "ts": crate::log::now_iso(), "run": crate::log::run()})
    }

    /// Log a commit before it is acknowledged; checkpoint when the log has grown.
    pub(crate) fn log_commit(&mut self, rec: Value) {
        if let (Some(v), Some(ts)) = (rec["v"].as_u64(), rec["ts"].as_str()) {
            self.commit_times.insert(v, ts.to_string());
        }
        let (keep_after, aged) = (self.keep_after(), self.history_due());
        let Some(p) = self.persist.as_mut() else { return };
        p.append(&rec).unwrap_or_else(|e| fatal(e));
        if p.due() || aged {
            if checkpoint_inline() {
                slow_checkpoint_for_tests();
                // The log still holds everything, so a failed checkpoint loses nothing.
                let r = p.checkpoint(&self.engine.model, Held { history: &self.history, loads: &self.loads, keep_after });
                let dir = p.dir().to_path_buf();
                self.adopt_history(&dir, &r);
                log_checkpoint(r);
            } else {
                self.checkpoint_wanted = true;
            }
        }
    }

    /// The wanted checkpoint's files, written from the committed state with the model held only
    /// shared (other writers held out by the caller, so neither the state nor the log moves:
    /// nothing on the shared path appends to the log). None: no checkpoint wanted.
    /// `give_way` (Dec 29): asked between its steps; a checkpoint whose log is overdue does not ask.
    pub fn checkpoint_beside(&self, give_way: &dyn Fn() -> bool) -> Option<(PathBuf, Result<Value, String>)> {
        let p = self.persist.as_ref().filter(|_| self.checkpoint_wanted)?;
        crash_point("checkpoint-beside");
        let overdue = p.overdue();
        let ask = || !overdue && give_way();
        Some((p.dir().to_path_buf(), checkpoint_giving_way(p.dir(), &self.engine.model, Held { history: &self.history, loads: &self.loads, keep_after: self.keep_after() }, &ask)))
    }

    /// Whether a checkpoint is wanted (made due by a commit, not yet made).
    pub fn checkpoint_pending(&self) -> bool {
        self.checkpoint_wanted && self.persist.is_some()
    }

    /// With the model held alone: take in a checkpoint's history files and start the log's count again.
    pub fn checkpoint_adopt(&mut self, dir: &Path, r: Result<Value, String>) {
        if r.as_ref().is_err_and(|e| e == GAVE_WAY) {
            return; // still wanted: made at the next quiet moment
        }
        self.checkpoint_wanted = false;
        if r.is_ok() {
            if let Some(p) = self.persist.as_mut() {
                p.checkpoint_done();
            }
        }
        self.adopt_history(dir, &r);
        log_checkpoint(r);
    }

    /// The oldest version an open sandbox stands on (its history after it stays for a refresh).
    pub fn keep_after(&self) -> u64 {
        self.sandboxes.iter().map(|s| s.base_version).min().unwrap_or(u64::MAX)
    }

    /// Dec 8: history older than the cutoff (history_days) is due to go: a checkpoint drops it.
    pub fn history_due(&self) -> bool {
        history_cut(self.commit_times.iter().map(|(v, t)| (*v, t.clone())), self.history_floor, self.keep_after().min(self.version)).is_some()
    }

    /// After a checkpoint: open the history files it wrote and drop the history they hold from
    /// memory (all of it: every commit was in the log the checkpoint folded). A file that will not
    /// open stops the server, so memory never holds history twice; recovery reads it from disk.
    /// Dec 8: what it dropped as older than the cutoff goes from memory too.
    pub fn adopt_history(&mut self, dir: &Path, report: &Result<Value, String>) {
        let Ok(r) = report else { return };
        if let Some(d) = r.get("history_dropped").filter(|d| !d.is_null()) {
            let files: std::collections::HashSet<&str> = d["files"].as_array().into_iter().flatten().filter_map(|f| f.as_str()).collect();
            self.loads.retain(|l| !files.iter().any(|f| l.is_file(f)));
            let floor = d["floor"].as_u64().unwrap_or(0);
            self.set_aside.retain(|v, _| *v > floor);
            self.history_floor = floor;
            self.dropped = dropped_from(&d["dropped"]);
            *self.activity_index.get_mut().unwrap_or_else(|p| p.into_inner()) = None;
        }
        let files = r["history_files"].as_array().cloned().unwrap_or_default();
        if files.is_empty() {
            if r.get("history_dropped").is_some_and(|d| !d.is_null()) {
                self.history = Default::default(); // it was all folded, and all older than the cutoff
            }
            return;
        }
        let reshapes = self.engine.model.reshapes.clone();
        let opened: Result<Vec<_>, String> = files.iter().map(|d| crate::loadhist::LoadHist::open(dir, d).map(|h| h.reshaped(&reshapes))).collect();
        match opened {
            Ok(list) => {
                self.loads.extend(list);
                self.history = Default::default();
            }
            Err(e) => fatal(format!("a history file the checkpoint wrote does not open: {e}")),
        }
    }

    /// Restore the committed state a directory holds (the engine already has its cells).
    pub fn restore(&mut self, doc: &Doc, dir: &Path) -> Result<(), String> {
        let reshapes = doc.reshape_list()?;
        self.loads = doc.loads.iter().map(|d| crate::loadhist::LoadHist::open(dir, d).map(|h| h.reshaped(&reshapes))).collect::<Result<_, _>>()?;
        self.version = doc.version;
        self.commit_times = doc.commits.iter().filter_map(|(v, c)| Some((v.parse().ok()?, c["ts"].as_str()?.to_string()))).collect();
        self.history_floor = doc.history_floor;
        self.dropped = dropped_from(&json!(doc.dropped));
        self.commit_about = doc.commits.iter().filter_map(|(v, c)| Some((v.parse().ok()?, c.get("about")?.clone()))).collect();
        self.next = u32::try_from(doc.next.max(1)).map_err(|_| "sandbox numbers overflow")?.into();
        for item in doc.history.values() {
            let key: CellKey = (item[0].as_u64().ok_or("bad history")? as usize, coord_from(&item[1])?);
            let list = item[2].as_array().ok_or("bad history")?.iter().map(hist_entry_from).collect::<Result<Vec<_>, _>>()?;
            self.history.insert(key, list);
        }
        let mut patterns = std::collections::HashMap::new();
        for item in doc.patterns.values() {
            patterns.insert((item[0].as_u64().ok_or("bad pattern")? as usize, coord_from(&item[1])?), pattern_from(&item[2])?);
        }
        self.patterns = std::sync::Arc::new(patterns);
        self.direct_ops = doc.direct_ops.iter().map(|(k, v)| (k.clone(), v.clone())).collect();
        self.restore_structure(&doc.structure)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crc_matches_zlib() {
        assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
        assert_eq!(crc32(b""), 0);
    }

    #[test]
    fn decimals_round_trip_exactly() {
        for text in ["0", "-0", "1.50", "-3E+1", "1.234E-7", "12345678901234567890.123456789"] {
            let crate::dec::Parsed::Finite(d) = Dec::parse(text).unwrap() else { panic!() };
            let back = dec_from(&dec_json(&d)).unwrap();
            assert_eq!(back.to_py_string(), d.to_py_string());
            assert_eq!((back.coef, back.exp, back.neg_zero), (d.coef, d.exp, d.neg_zero));
        }
    }

    #[test]
    fn torn_and_corrupt_logs() {
        let dir = std::env::temp_dir().join(format!("niisa-log-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join(LOG);
        let line = |v: &Value| {
            let b = v.to_string();
            format!("{b}\t{:08x}\n", crc32(b.as_bytes()))
        };
        let (a, b) = (line(&json!({"kind": "ids", "next": 64})), line(&json!({"kind": "ids", "next": 128})));
        // Cut short: the first record stands.
        std::fs::write(&path, format!("{a}{}", &b[..b.len() / 2])).unwrap();
        let (r, good, len) = read_log(&path).unwrap();
        assert_eq!((r.len(), good as usize), (1, a.len()));
        assert!(len > good);
        // A last line written in full and damaged since is not dropped, wherever a bit changed.
        for bit in 0..b.len() * 8 {
            let mut bytes = format!("{a}{b}").into_bytes();
            bytes[a.len() + bit / 8] ^= 1 << (bit % 8);
            std::fs::write(&path, bytes).unwrap();
            // the checksum's letters read the same in either case: the record is whole
            if let Ok((r, _, _)) = read_log(&path) {
                assert_eq!(r.len(), 2, "bit {bit}");
            }
        }
        // A damaged line before a good one is corruption.
        std::fs::write(&path, format!("{}{b}", a.replace("64", "65"))).unwrap();
        assert!(read_log(&path).is_err());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
