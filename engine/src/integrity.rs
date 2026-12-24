// SPDX-License-Identifier: AGPL-3.0-only
//! Checksums in the engine's data files (Dec 19). A changed byte in a cube file was served as a
//! different number, with no warning. Every file niisa writes into an engine directory now carries
//! a CRC-32 of its own contents, checked each time the model opens, and before a fold or a merge
//! rewrites what the file holds (a damaged file rewritten would get a good checksum). A file that
//! fails is named and the model is not opened. The commit log has its own, per record (persist.rs).
//!
//! A binary file (a cube's .bin, a segment, a load's or the commits' history) ends with
//! `NIISACRC` and the CRC-32 (u32, little-endian) of every byte before. A JSON file's last key is
//! `"crc32"`, the CRC-32 of every byte before its comma, so the file is still JSON. A set-aside's
//! records are checked against the CRC-32s in the aside/<version>.json that names them. Files
//! without a checksum (written by earlier versions, or by the Python exporter) open as before.

use serde_json::Value;
use std::collections::HashMap;
use std::os::unix::fs::{FileExt, MetadataExt};
use std::path::{Path, PathBuf};

const MAGIC: &[u8; 8] = b"NIISACRC";
/// What a binary file's checksum adds to its length.
pub const TRAILER: usize = 12;
const KEY: &[u8; 10] = b",\"crc32\":\"";
/// `,"crc32":"01234567"}`
const JSON_TAIL: usize = 20;
/// Files are read this much at a time, the parts checked on every core and combined.
const PART: u64 = 8 << 20;

pub fn crc(bytes: &[u8]) -> u32 {
    crc32fast::hash(bytes)
}

pub fn trailer(crc: u32) -> [u8; TRAILER] {
    let mut t = [0u8; TRAILER];
    t[..8].copy_from_slice(MAGIC);
    t[8..].copy_from_slice(&crc.to_le_bytes());
    t
}

/// A binary file's bytes with its checksum.
pub fn seal_bin(mut bytes: Vec<u8>) -> Vec<u8> {
    let t = trailer(crc(&bytes));
    bytes.extend_from_slice(&t);
    bytes
}

/// A JSON object's bytes with its checksum as the last key (an empty object stays as it is).
pub fn seal_json(mut bytes: Vec<u8>) -> Vec<u8> {
    while bytes.last().is_some_and(u8::is_ascii_whitespace) {
        bytes.pop();
    }
    if bytes.len() <= 2 || bytes.last() != Some(&b'}') {
        return bytes;
    }
    bytes.pop();
    let c = crc(&bytes);
    bytes.extend_from_slice(KEY);
    bytes.extend_from_slice(format!("{c:08x}\"}}").as_bytes());
    bytes
}

/// Write a JSON file whole (persist::write_atomic) with its checksum.
pub fn write_json(path: &Path, bytes: Vec<u8>) -> Result<(), String> {
    crate::persist::write_atomic(path, &seal_json(bytes))
}

fn damaged(path: &Path, what: &str) -> String {
    format!("{}: this file is damaged ({what}), so its model is not opened. Restore the model's folder from a backup; niisa check DIR --files names every damaged file, in a model or in a backup", path.display())
}

/// Where the checked bytes end, and the checksum they must have.
enum Seal {
    None,
    At(u64, u32),
}

/// What a file's first 32 and last 20 bytes (fewer in a shorter file) say about its checksum.
fn seal_of(path: &Path, len: u64, head: &[u8], tail: &[u8]) -> Result<Seal, String> {
    let same = |a: &[u8], b: &[u8]| a.iter().zip(b).filter(|(x, y)| x == y).count();
    // A cube file's length follows from its header.
    if head.len() >= 24 && head.starts_with(b"MOLAPCU") {
        let nd = u32::from_le_bytes(head[8..12].try_into().unwrap()) as u64;
        let rows = u64::from_le_bytes(head[12..20].try_into().unwrap());
        let at = if head[7] == b'3' { 32 } else { 24 };
        let end = nd.checked_mul(4).and_then(|w| w.checked_add(8)).and_then(|w| w.checked_mul(rows)).and_then(|b| b.checked_add(at));
        if end == Some(len) {
            return Ok(Seal::None);
        }
        if end.and_then(|e| e.checked_add(TRAILER as u64)) != Some(len) {
            return Err(damaged(path, "its length is not what its header says"));
        }
    }
    if tail.len() >= TRAILER {
        let t = &tail[tail.len() - TRAILER..];
        match same(&t[..8], MAGIC) {
            8 => return Ok(Seal::At(len - TRAILER as u64, u32::from_le_bytes(t[8..].try_into().unwrap()))),
            6 | 7 => return Err(damaged(path, "its checksum cannot be read")),
            _ if head.starts_with(b"MOLAPCU") => return Err(damaged(path, "its checksum cannot be read")),
            _ => {}
        }
    }
    if tail.len() == JSON_TAIL {
        match same(&tail[..10], KEY) + same(&tail[18..], b"\"}") {
            12 => {
                let hex = std::str::from_utf8(&tail[10..18]).ok().filter(|h| h.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')));
                return match hex.and_then(|h| u32::from_str_radix(h, 16).ok()) {
                    Some(c) => Ok(Seal::At(len - JSON_TAIL as u64, c)),
                    None => Err(damaged(path, "its checksum cannot be read")),
                };
            }
            10 | 11 => return Err(damaged(path, "its checksum cannot be read")),
            _ => {}
        }
    }
    Ok(Seal::None)
}

const MISMATCH: &str = "its contents do not match its checksum";

/// A file's bytes checked, without its checksum, and whether it had one.
fn unseal(path: &Path, mut bytes: Vec<u8>) -> Result<(Vec<u8>, bool), String> {
    let n = bytes.len();
    let Seal::At(end, want) = seal_of(path, n as u64, &bytes[..n.min(32)], &bytes[n - n.min(JSON_TAIL)..])? else { return Ok((bytes, false)) };
    let json = n - end as usize == JSON_TAIL;
    bytes.truncate(end as usize);
    if crc(&bytes) != want {
        return Err(damaged(path, MISMATCH));
    }
    if json {
        bytes.push(b'}');
    }
    Ok((bytes, true))
}

/// Read a file whole, checked; its checksum left out (a JSON file without its "crc32").
pub fn read(path: &Path) -> Result<Vec<u8>, String> {
    let bytes = std::fs::read(path).map_err(|e| format!("{}: {e}", path.display()))?;
    Ok(unseal(path, bytes)?.0)
}

/// `read`, as JSON.
pub fn read_json(path: &Path) -> Result<Value, String> {
    serde_json::from_slice(&read(path)?).map_err(|e| format!("{}: {e}", path.display()))
}

/// Check bytes read from `path` (whole, its checksum still on them).
pub fn check_bytes(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let n = bytes.len();
    match seal_of(path, n as u64, &bytes[..n.min(32)], &bytes[n - n.min(JSON_TAIL)..])? {
        Seal::At(end, want) if crc(&bytes[..end as usize]) != want => Err(damaged(path, MISMATCH)),
        _ => Ok(()),
    }
}

/// The CRC-32 of a file's first `len` bytes.
fn crc_of(file: &std::fs::File, len: u64) -> std::io::Result<u32> {
    use rayon::prelude::*;
    let part = |i: u64| -> std::io::Result<crc32fast::Hasher> {
        let at = i * PART;
        let mut buf = vec![0u8; (len - at).min(PART) as usize];
        file.read_exact_at(&mut buf, at)?;
        let mut h = crc32fast::Hasher::new();
        h.update(&buf);
        Ok(h)
    };
    let parts = (0..len.div_ceil(PART)).into_par_iter().map(part).collect::<std::io::Result<Vec<_>>>()?;
    let mut all = crc32fast::Hasher::new();
    parts.iter().for_each(|p| all.combine(p));
    Ok(all.finalize())
}

/// The CRC-32 of a whole file.
pub fn crc_file(path: &Path) -> Result<u32, String> {
    let io = |e: std::io::Error| format!("{}: {e}", path.display());
    let f = std::fs::File::open(path).map_err(io)?;
    let len = f.metadata().map_err(io)?.len();
    crc_of(&f, len).map_err(io)
}

/// Add its checksum to a binary file just written (before it is synced and renamed into place).
pub fn seal_file(path: &Path) -> Result<(), String> {
    use std::io::Write;
    let t = trailer(crc_file(path)?);
    std::fs::OpenOptions::new().append(true).open(path).and_then(|mut f| f.write_all(&t)).map_err(|e| format!("{}: {e}", path.display()))
}

/// Check a file without holding it in memory; whether it has a checksum.
pub fn verify(path: &Path) -> Result<bool, String> {
    let io = |e: std::io::Error| format!("{}: {e}", path.display());
    let f = std::fs::File::open(path).map_err(io)?;
    let len = f.metadata().map_err(io)?.len();
    let (mut head, mut tail) = (vec![0u8; len.min(32) as usize], vec![0u8; len.min(JSON_TAIL as u64) as usize]);
    f.read_exact_at(&mut head, 0).map_err(io)?;
    let tail_at = len - tail.len() as u64;
    f.read_exact_at(&mut tail, tail_at).map_err(io)?;
    match seal_of(path, len, &head, &tail)? {
        Seal::None => Ok(false),
        Seal::At(end, want) if crc_of(&f, end).map_err(io)? == want => Ok(true),
        Seal::At(..) => Err(damaged(path, MISMATCH)),
    }
}

/// A file as it was when it was checked: its length, inode and time of change.
type Stamp = (u64, u64, i64, i64);

static CHECKED: std::sync::Mutex<Option<HashMap<PathBuf, (Stamp, bool)>>> = std::sync::Mutex::new(None);

/// `verify`, once for each file this process opens (a start reads a history file in several
/// steps): a file not written since it was checked is not read again.
pub fn verify_once(path: &Path) -> Result<bool, String> {
    let m = std::fs::metadata(path).map_err(|e| format!("{}: {e}", path.display()))?;
    let stamp = (m.len(), m.ino(), m.mtime(), m.mtime_nsec());
    let seen = CHECKED.lock().unwrap_or_else(|e| e.into_inner()).as_ref().and_then(|c| c.get(path).copied());
    if let Some((_, sealed)) = seen.filter(|(s, _)| *s == stamp) {
        return Ok(sealed);
    }
    let sealed = verify(path)?;
    CHECKED.lock().unwrap_or_else(|e| e.into_inner()).get_or_insert_with(HashMap::new).insert(path.to_path_buf(), (stamp, sealed));
    Ok(sealed)
}

/// A set-aside's records file against the CRC-32 its description holds (none in older ones).
pub fn check_aside(path: &Path, want: &Value) -> Result<bool, String> {
    let Some(want) = want.as_str() else { return Ok(false) };
    if format!("{:08x}", crc_file(path)?) != want {
        return Err(damaged(path, MISMATCH));
    }
    Ok(true)
}

/// What `scan` found: files checked, those of them without a checksum, and each damaged one's problem.
#[derive(Default)]
pub struct Scan {
    pub checked: usize,
    pub unsealed: usize,
    pub damaged: Vec<String>,
}

/// Check every data file of an engine directory but its commit log, reading each once.
pub fn scan(engine: &Path) -> Scan {
    let mut s = Scan::default();
    let mut files: Vec<PathBuf> = Vec::new();
    let mut folders = vec![engine.to_path_buf(), engine.join("loads"), engine.join("aside")];
    folders.extend(std::fs::read_dir(engine.join("segments")).into_iter().flatten().flatten().map(|e| e.path()).filter(|p| p.is_dir()));
    for f in folders {
        files.extend(std::fs::read_dir(&f).into_iter().flatten().flatten().map(|e| e.path()).filter(|p| {
            p.is_file() && p.extension().and_then(|x| x.to_str()).is_some_and(|x| matches!(x, "bin" | "text" | "json" | "load" | "hist"))
        }));
    }
    files.sort();
    let mut note = |p: &Path, r: Result<bool, String>| match r {
        Ok(sealed) => {
            s.checked += 1;
            s.unsealed += usize::from(!sealed);
        }
        Err(_) if !p.exists() => {} // a running server folded it away
        Err(e) => {
            s.checked += 1;
            s.damaged.push(e);
        }
    };
    for p in &files {
        note(p, verify(p));
        if p.parent().is_some_and(|d| d.ends_with("aside")) {
            let doc = read_json(p).unwrap_or(Value::Null);
            for a in doc["asides"].as_array().into_iter().flatten() {
                for k in ["at_drop", "before"] {
                    if let Some(n) = a[k].as_str() {
                        let f = p.with_file_name(n);
                        note(&f, check_aside(&f, &a[format!("{k}_crc32")]));
                    }
                }
            }
        }
    }
    s
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bin(rows: u64) -> Vec<u8> {
        let mut b = b"MOLAPCU2".to_vec();
        b.extend_from_slice(&1u32.to_le_bytes());
        b.extend_from_slice(&rows.to_le_bytes());
        b.extend_from_slice(&2u32.to_le_bytes());
        b.extend((0..rows as u32).flat_map(u32::to_le_bytes));
        b.extend((0..rows as i64).flat_map(|v| (v * 7).to_le_bytes()));
        b
    }

    /// Every single bit of a sealed file, turned over, is found; a file without a seal passes.
    #[test]
    fn every_changed_bit_is_found() {
        let dir = std::env::temp_dir().join(format!("niisa-crc-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut hist = b"NIISAHIST1\n".to_vec();
        hist.extend_from_slice(&[7; 60]);
        let doc = br#"{"format":1,"cells":[[[0,5],"a"],[[2,1],null]]}"#.to_vec();
        for (name, plain, sealed) in [("a.bin", bin(5), seal_bin(bin(5))), ("a.hist", hist.clone(), seal_bin(hist)), ("a.text", doc.clone(), seal_json(doc))] {
            let path = dir.join(name);
            std::fs::write(&path, &plain).unwrap();
            assert!(!verify(&path).unwrap() && read(&path).unwrap() == plain, "{name}");
            std::fs::write(&path, &sealed).unwrap();
            assert!(verify(&path).unwrap() && read(&path).unwrap() == plain, "{name}");
            for bit in 0..sealed.len() * 8 {
                let mut b = sealed.clone();
                b[bit / 8] ^= 1 << (bit % 8);
                std::fs::write(&path, &b).unwrap();
                assert!(verify(&path).is_err() && read(&path).is_err() && check_bytes(&path, &b).is_err(), "{name}: bit {bit}");
            }
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_sealed_document_is_json() {
        let v: Value = serde_json::from_slice(&seal_json(b"{\n  \"name\": \"M\"\n}\n".to_vec())).unwrap();
        assert!(v["name"] == "M" && v["crc32"].as_str().unwrap().len() == 8);
        assert_eq!(seal_json(b"{}".to_vec()), b"{}");
        assert_eq!(crc(b"123456789"), crate::persist::crc32(b"123456789"));
    }

    #[test]
    fn a_large_file_in_parts() {
        let path = std::env::temp_dir().join(format!("niisa-crc-large-{}", std::process::id()));
        let bytes: Vec<u8> = (0..PART as usize * 2 + 12_345).map(|i| (i * 31 % 251) as u8).collect();
        std::fs::write(&path, &bytes).unwrap();
        assert_eq!(crc_file(&path).unwrap(), crc(&bytes));
        seal_file(&path).unwrap();
        assert!(verify(&path).unwrap());
        std::fs::remove_file(&path).unwrap();
    }
}
