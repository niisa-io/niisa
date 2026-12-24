// SPDX-License-Identifier: AGPL-3.0-only
//! The list of an engine directory's data files (files.json, Dec 20). A data file that is not
//! there was taken for a cube without cells: of 33 files of a small model, deleted one at a time,
//! 22 gave other numbers with no warning. The list says which files there must be; a model with one
//! missing is not opened, and the file is named (recover, so every command and each checkpoint).
//!
//! files.json: `{"files": [...], "state": true}` and its checksum (integrity.rs). It lists the
//! cubes' .bin and .text files, their segments, the set-asides and the kept model document. Load
//! and history files are not in it: state.json and the commit log name those. `state`: the
//! directory has a state.json, and so a commit log. state.json says `"files": true` once the
//! directory has a list, so that the list cannot go missing unseen either. A state.json without it
//! was written by an earlier version, which does not keep the list: the list is then ignored, and
//! made again from the files there when a server next opens the model to write.
//!
//! A crash at any point leaves a directory that opens:
//! - a file is listed only once it is written, and taken off the list before it is deleted;
//! - a checkpoint writes its data files, then the list, then state.json. A listed segment past
//!   state.json's version is from a checkpoint that stopped between the two: it does not count
//!   (segments.rs), and need not be there;
//! - a fold deletes the segments its new base holds before the list drops them: a listed segment
//!   need not be there when its cube's base holds it (`through`).

use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::path::Path;
use std::sync::Mutex;

pub const FILE: &str = "files.json";

/// One change of a list at a time (a link's cube is saved while a checkpoint runs).
static CHANGING: Mutex<()> = Mutex::new(());

/// What state.json says of itself: there, its version, and whether the directory has a list.
#[derive(Clone, Copy, Default)]
pub struct State {
    pub there: bool,
    pub version: u64,
    pub listed: bool,
}

fn state_of(dir: &Path) -> State {
    #[derive(serde::Deserialize)]
    struct Head {
        #[serde(default)]
        version: u64,
        #[serde(default)]
        files: bool,
    }
    let path = dir.join(crate::persist::STATE);
    let head = std::fs::read(&path).ok().and_then(|b| serde_json::from_slice::<Head>(&b).ok());
    State { there: path.exists(), version: head.as_ref().map_or(0, |h| h.version), listed: head.is_some_and(|h| h.files) }
}

/// The list, and whether it says there is a state.json; None without one.
fn read(dir: &Path) -> Result<Option<(BTreeSet<String>, bool)>, String> {
    let path = dir.join(FILE);
    if !path.exists() {
        return Ok(None);
    }
    let v = crate::integrity::read_json(&path)?;
    let files = v["files"].as_array().ok_or_else(|| format!("{}: no list of files", path.display()))?;
    Ok(Some((files.iter().filter_map(|f| f.as_str().map(String::from)).collect(), v["state"] == true)))
}

fn write(dir: &Path, files: &BTreeSet<String>, state: bool) -> Result<(), String> {
    crate::integrity::write_json(&dir.join(FILE), json!({"files": files, "state": state}).to_string().into_bytes())
}

/// The data files there now, as the list names them.
fn on_disk(dir: &Path) -> Result<BTreeSet<String>, String> {
    let names = |folder: &str| -> Result<Vec<(String, bool)>, String> {
        let path = dir.join(folder);
        let entries = match std::fs::read_dir(&path) {
            Ok(e) => e,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(e) => return Err(format!("{}: {e}", path.display())),
        };
        let mut out = Vec::new();
        for e in entries {
            let e = e.map_err(|e| format!("{}: {e}", path.display()))?;
            out.extend(e.file_name().into_string().ok().map(|n| (n, e.path().is_dir())));
        }
        Ok(out)
    };
    let cells = |n: &str| n.ends_with(".bin") || n.ends_with(".text");
    let mut out = BTreeSet::new();
    for (n, folder) in names("")? {
        if !folder && (cells(&n) || n == "source.json" || n == crate::persist::SOURCE_VERSION) {
            out.insert(n);
        }
    }
    for (stem, folder) in names(crate::segments::DIR)? {
        if folder {
            let f = format!("{}/{stem}", crate::segments::DIR);
            out.extend(names(&f)?.into_iter().filter(|(n, d)| !d && cells(n)).map(|(n, _)| format!("{f}/{n}")));
        }
    }
    out.extend(names("aside")?.into_iter().filter(|(n, d)| !d && !n.ends_with(".tmp")).map(|(n, _)| format!("aside/{n}")));
    Ok(out)
}

/// A listed segment that need not be there: past state.json's version, or held by its cube's base.
fn not_needed(dir: &Path, file: &str, version: u64) -> bool {
    let Some((stem, name)) = file.strip_prefix(crate::segments::DIR).and_then(|f| f.strip_prefix('/')).and_then(|f| f.rsplit_once('/')) else { return false };
    let Some((seq, ext)) = name.rsplit_once('.').and_then(|(s, e)| Some((s.parse::<u64>().ok()?, e))) else { return false };
    let base = dir.join(format!("{stem}.{ext}"));
    let through = if ext == "bin" { crate::load::base_header(&base).map_or(0, |h| h.0) } else { crate::text::through(&base).unwrap_or(0) };
    seq > version || seq <= through
}

/// Whether the list says there is a state.json (a first start may have stopped before it did).
pub fn complete(dir: &Path) -> bool {
    read(dir).ok().flatten().is_some_and(|(_, state)| state)
}

/// The files that should be in the directory and are not.
pub fn missing(dir: &Path) -> Result<Vec<String>, String> {
    missing_for(dir, state_of(dir))
}

pub fn missing_for(dir: &Path, state: State) -> Result<Vec<String>, String> {
    if state.there && !state.listed {
        return Ok(Vec::new());
    }
    let Some((files, has_state)) = read(dir)? else {
        return Ok(if state.listed { vec![FILE.into()] } else { Vec::new() });
    };
    let mut out = Vec::new();
    if has_state && !state.there {
        out.push(crate::persist::STATE.to_string());
    }
    if (has_state || state.there) && !dir.join(crate::persist::LOG).exists() {
        out.push(crate::persist::LOG.to_string());
    }
    let version = if state.there { state.version } else { u64::MAX };
    out.extend(files.into_iter().filter(|f| !dir.join(f).exists() && !not_needed(dir, f, version)));
    Ok(out)
}

/// Why a model with files missing is not opened.
pub fn problem(dir: &Path, missing: &[String]) -> String {
    let shown = missing.iter().take(5).map(|f| dir.join(f).display().to_string()).collect::<Vec<_>>().join(", ");
    let more = if missing.len() > 5 { format!(" and {} more", missing.len() - 5) } else { String::new() };
    let (is, it) = if missing.len() == 1 { ("file is", "it") } else { ("files are", "them") };
    if missing == [FILE] {
        return format!("{shown}: this file is missing. It lists the model's data files, so without it niisa cannot tell whether others are missing too. Restore the model's folder from a backup; or, if you are sure the others are all there, niisa repair makes the list again.");
    }
    format!("{shown}{more}: {} data {is} missing, so the model is not opened: without {it} its numbers would be wrong. Restore the model's folder from a backup (niisa check BACKUP --files says first whether the backup is whole).", missing.len())
}

/// Refuse a directory with files missing.
pub fn check(dir: &Path, state: State) -> Result<(), String> {
    let gone = missing_for(dir, state)?;
    if gone.is_empty() { Ok(()) } else { Err(problem(dir, &gone)) }
}

/// Write the list of the files there now, less those about to be deleted (`going`). A file the
/// old list has and the directory lacks is an error: it went missing while the process ran.
pub fn update(dir: &Path, going: &BTreeSet<String>) -> Result<(), String> {
    let _one = CHANGING.lock().unwrap_or_else(|e| e.into_inner());
    let state = state_of(dir);
    let mut gone = missing_for(dir, state)?;
    gone.retain(|f| f != FILE && f != crate::persist::LOG && !going.contains(f));
    if !gone.is_empty() {
        return Err(problem(dir, &gone));
    }
    let files: BTreeSet<String> = on_disk(dir)?.into_iter().filter(|f| !going.contains(f)).collect();
    if read(dir).ok().flatten().is_some_and(|(old, s)| old == files && s == state.there) {
        return Ok(());
    }
    write(dir, &files, state.there)
}

/// Take the files there now as the model's: for a directory without a list, or whose list an
/// earlier version of niisa left behind.
pub fn start(dir: &Path, state: bool) -> Result<(), String> {
    let _one = CHANGING.lock().unwrap_or_else(|e| e.into_inner());
    write(dir, &on_disk(dir)?, state)
}

/// Empty the list, before a compile starts the directory over.
pub fn clear(dir: &Path) -> Result<(), String> {
    let _one = CHANGING.lock().unwrap_or_else(|e| e.into_inner());
    if dir.join(FILE).exists() { write(dir, &BTreeSet::new(), false) } else { Ok(()) }
}

/// Add a file just written outside a checkpoint, or take one off before it is deleted.
pub fn set(dir: &Path, file: &str, listed: bool) -> Result<(), String> {
    let _one = CHANGING.lock().unwrap_or_else(|e| e.into_inner());
    let Some((mut files, state)) = read(dir)? else { return Ok(()) };
    let changed = if listed { files.insert(file.to_string()) } else { files.remove(file) };
    if changed { write(dir, &files, state) } else { Ok(()) }
}

/// state.json with the mark that its directory has a list.
pub fn marked(mut state: Value) -> Value {
    state["files"] = json!(true);
    state
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::persist::{LOG, STATE};

    fn dir(name: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("niisa-files-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(d.join("segments/Sales")).unwrap();
        for f in ["Sales.bin", "Sales.text", "source.json", "segments/Sales/00000000000000000007.bin", LOG] {
            std::fs::write(d.join(f), b"{}").unwrap();
        }
        std::fs::write(d.join(STATE), br#"{"version": 7, "files": true}"#).unwrap();
        start(&d, true).unwrap();
        d
    }

    #[test]
    fn each_file_is_missed() {
        let d = dir("each");
        assert!(missing(&d).unwrap().is_empty());
        for f in ["Sales.bin", "Sales.text", "source.json", "segments/Sales/00000000000000000007.bin", LOG, STATE, FILE] {
            let kept = std::fs::read(d.join(f)).unwrap();
            std::fs::remove_file(d.join(f)).unwrap();
            assert_eq!(missing(&d).unwrap(), vec![f.to_string()]);
            std::fs::write(d.join(f), kept).unwrap();
        }
        std::fs::remove_file(d.join("Sales.bin")).unwrap();
        assert!(update(&d, &BTreeSet::new()).is_err(), "a file gone is not dropped from the list");
        std::fs::remove_dir_all(&d).unwrap();
    }

    /// What a crash or an earlier version leaves is not taken for a missing file.
    #[test]
    fn what_need_not_be_there() {
        let d = dir("need");
        std::fs::remove_file(d.join("segments/Sales/00000000000000000007.bin")).unwrap();
        std::fs::write(d.join(STATE), br#"{"version": 6, "files": true}"#).unwrap();
        assert!(missing(&d).unwrap().is_empty(), "a segment past state.json's version");
        std::fs::write(d.join(STATE), br#"{"version": 7, "files": true}"#).unwrap();
        assert_eq!(missing(&d).unwrap().len(), 1);
        let mut base = b"MOLAPCU3".to_vec();
        base.extend([0u8; 16]);
        base.extend(7u64.to_le_bytes());
        std::fs::write(d.join("Sales.bin"), base).unwrap();
        assert!(missing(&d).unwrap().is_empty(), "a segment its base holds");
        std::fs::remove_file(d.join("Sales.text")).unwrap();
        std::fs::write(d.join(STATE), br#"{"version": 7}"#).unwrap();
        assert!(missing(&d).unwrap().is_empty(), "an earlier version has written since");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn files_come_and_go() {
        let d = dir("go");
        std::fs::write(d.join("Link.bin"), b"x").unwrap();
        set(&d, "Link.bin", true).unwrap();
        std::fs::remove_file(d.join("Link.bin")).unwrap();
        assert_eq!(missing(&d).unwrap(), vec!["Link.bin".to_string()]);
        set(&d, "Link.bin", false).unwrap();
        assert!(missing(&d).unwrap().is_empty());
        let going: BTreeSet<String> = ["Sales.text".to_string()].into();
        update(&d, &going).unwrap();
        std::fs::remove_file(d.join("Sales.text")).unwrap();
        assert!(missing(&d).unwrap().is_empty());
        std::fs::remove_dir_all(&d).unwrap();
    }
}
