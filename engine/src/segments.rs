// SPDX-License-Identifier: AGPL-3.0-only
//! Incremental cube files (performance fix 2, Nov 28): a checkpoint writes only the cells it
//! changed, as a segment, rather than rewriting the cube's whole `<Cube>.bin` (in the full-size
//! scale test every load's checkpoint rewrote Monthly Sales: 20.7 to 29 s, growing with the cube).
//!
//! A cube's files: the base, `<Cube>.bin` and `<Cube>.text` as before, and its segments,
//! `segments/<Cube>/<seq>.bin` and `<seq>.text`, numbered by the version of the checkpoint that
//! wrote them. A segment holds the cells that checkpoint changed, a 0 (or a null text) for a cell
//! it cleared, in the base's formats. The cube's cells are the base's, then each segment's in
//! order, the later value winning.
//!
//! A base names the last segment it holds (`through`: in the header of a MOLAPCU3 `.bin`, a
//! `through` key in a `.text`), so a base written over its segments (a fold, or a replacing
//! load) stays right if the process stops before the old segments are deleted: they are ignored,
//! and deleted at the next write. Segments are deleted oldest first.
//!
//! A segment counts once state.json's version reaches its number: a checkpoint writes its
//! segments, then state.json. A segment past state.json's version is from a checkpoint that
//! stopped before it; its commits are still in the log, which replays them. Readers skip such a
//! segment, and the process holding the lock deletes it (`tidy`) before it writes a checkpoint
//! or a base, so a log cut back by `niisa repair` can never bring its cells back.
//!
//! A cube's segments fold into a new base once there are more than `MAX_SEGMENTS` of them or
//! their cells pass a quarter of the base's, so restarts read few files and the whole-cube
//! rewrite happens once in many checkpoints.

use std::path::{Path, PathBuf};

pub const DIR: &str = "segments";
/// Fold once a cube has more segments than this.
pub const MAX_SEGMENTS: usize = 8;

/// The folder of a cube's segments (file stem as `Model::file_stem`).
pub fn folder(dir: &Path, stem: &str) -> PathBuf {
    dir.join(DIR).join(stem)
}

pub fn path(dir: &Path, stem: &str, seq: u64, ext: &str) -> PathBuf {
    folder(dir, stem).join(format!("{seq:020}.{ext}"))
}

/// A cube's segments with extension `ext` ("bin" or "text") after `through` and up to `upto`
/// (state.json's version, `confirmed`; a checkpoint's own version while it writes), oldest first.
pub fn list(dir: &Path, stem: &str, ext: &str, through: u64, upto: u64) -> Result<Vec<(u64, PathBuf)>, String> {
    Ok(all(dir, stem, ext)?.into_iter().filter(|(s, _)| *s > through && *s <= upto).collect())
}

/// The version up to which segments count: state.json's (0 without one).
pub fn confirmed(dir: &Path) -> u64 {
    #[derive(serde::Deserialize)]
    struct Version {
        version: u64,
    }
    std::fs::read(dir.join(crate::persist::STATE)).ok().and_then(|b| serde_json::from_slice::<Version>(&b).ok()).map_or(0, |v| v.version)
}

/// Delete every segment past state.json's version (a checkpoint that stopped before it). Only
/// for the process holding the directory's lock.
pub fn tidy(dir: &Path) -> Result<(), String> {
    // Without a state.json to say how far they count, every segment would look left over
    // (Dec 20: a compile over a directory whose state.json was missing deleted them all).
    let state = dir.join(crate::persist::STATE);
    if state.exists() {
        crate::integrity::verify(&state)?;
    } else if std::fs::read_dir(dir.join(DIR)).is_ok_and(|mut d| d.next().is_some()) {
        return Err(crate::manifest::problem(dir, &[crate::persist::STATE.to_string()])); // also without a list
    }
    let gone = crate::manifest::missing(dir)?;
    if !gone.is_empty() {
        return Err(crate::manifest::problem(dir, &gone));
    }
    let upto = confirmed(dir);
    let Ok(entries) = std::fs::read_dir(dir.join(DIR)) else { return Ok(()) };
    for e in entries.flatten() {
        let Some(stem) = e.file_name().to_str().map(str::to_string) else { continue };
        for ext in ["bin", "text"] {
            for (seq, p) in all(dir, &stem, ext)?.into_iter().rev() {
                if seq > upto {
                    std::fs::remove_file(&p).map_err(|e| format!("{}: {e}", p.display()))?;
                }
            }
        }
    }
    Ok(())
}

fn all(dir: &Path, stem: &str, ext: &str) -> Result<Vec<(u64, PathBuf)>, String> {
    let f = folder(dir, stem);
    let entries = match std::fs::read_dir(&f) {
        Ok(e) => e,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(format!("{}: {e}", f.display())),
    };
    let mut out = Vec::new();
    for e in entries {
        let p = e.map_err(|e| format!("{}: {e}", f.display()))?.path();
        let name = p.file_name().and_then(|n| n.to_str()).unwrap_or("");
        if let Some(seq) = name.strip_suffix(&format!(".{ext}")).filter(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())).and_then(|s| s.parse::<u64>().ok()) {
            out.push((seq, p));
        }
    }
    out.sort();
    Ok(out)
}

/// The newest segment number of either kind up to `upto` (0: none).
pub fn newest(dir: &Path, stem: &str, upto: u64) -> Result<u64, String> {
    Ok(all(dir, stem, "bin")?.iter().chain(&all(dir, stem, "text")?).map(|(s, _)| *s).filter(|&s| s <= upto).max().unwrap_or(0))
}

/// Delete the segments with extension `ext` a base holds (`through` and before), oldest first.
pub fn drop_through(dir: &Path, stem: &str, ext: &str, through: u64) -> Result<(), String> {
    for (seq, p) in all(dir, stem, ext)? {
        if seq <= through {
            std::fs::remove_file(&p).map_err(|e| format!("{}: {e}", p.display()))?;
        }
    }
    Ok(())
}

/// Delete every segment of a cube (its data files were removed or start again empty).
pub fn remove_all(dir: &Path, stem: &str) {
    let _ = std::fs::remove_dir_all(folder(dir, stem));
}

/// Delete every cube's segments (commits discarded).
pub fn remove_every(dir: &Path) {
    let _ = std::fs::remove_dir_all(dir.join(DIR));
}

/// Write a segment file atomically, creating the cube's folder.
pub fn write(dir: &Path, stem: &str, seq: u64, ext: &str, bytes: &[u8]) -> Result<PathBuf, String> {
    let f = folder(dir, stem);
    if !f.exists() {
        std::fs::create_dir_all(&f).map_err(|e| format!("{}: {e}", f.display()))?;
        crate::persist::sync_dir(&dir.join(DIR))?;
        crate::persist::sync_dir(dir)?;
    }
    let p = path(dir, stem, seq, ext);
    crate::persist::write_atomic(&p, bytes)?;
    Ok(p)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn listed_in_order_after_through() {
        let dir = std::env::temp_dir().join(format!("niisa-seg-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        for s in [12u64, 3, 40] {
            write(&dir, "Sales", s, "bin", b"x").unwrap();
        }
        write(&dir, "Sales", 7, "text", b"{}").unwrap();
        std::fs::write(folder(&dir, "Sales").join("notes.bin"), b"").unwrap();
        let seqs = |t| list(&dir, "Sales", "bin", t, u64::MAX).unwrap().into_iter().map(|(s, _)| s).collect::<Vec<_>>();
        assert_eq!(seqs(0), vec![3, 12, 40]);
        assert_eq!(seqs(12), vec![40]);
        assert_eq!(list(&dir, "Sales", "bin", 0, 12).unwrap().len(), 2);
        assert_eq!(newest(&dir, "Sales", u64::MAX).unwrap(), 40);
        assert_eq!(newest(&dir, "Sales", 39).unwrap(), 12);
        drop_through(&dir, "Sales", "bin", 12).unwrap();
        assert_eq!(seqs(0), vec![40]);
        assert_eq!(list(&dir, "Sales", "text", 0, u64::MAX).unwrap().len(), 1);
        std::fs::write(dir.join(crate::persist::STATE), br#"{"version": 30}"#).unwrap();
        tidy(&dir).unwrap();
        assert!(seqs(0).is_empty(), "40 is past state.json's version");
        assert_eq!(list(&dir, "Sales", "text", 0, u64::MAX).unwrap().len(), 1);
        remove_all(&dir, "Sales");
        assert!(seqs(0).is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
