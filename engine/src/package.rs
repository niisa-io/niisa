// SPDX-License-Identifier: AGPL-3.0-only
//! Model packages (roadmap, Nov 30): one file holding a model, to give it to someone else.
//!
//! A package is a gzip-compressed tar file named `<anything>.niisa.tar.gz`, kept in the models
//! folder's `packages/` folder. It holds:
//! - `niisa-package.json`: the manifest (package format, the model's name and version, its cubes
//!   with how many cells each holds);
//! - `model.json`: the committed model document (attribute values are in data/, as `niisa model`
//!   writes them);
//! - `data/<Cube>.csv` and `data/<Dimension>.attributes.csv`: every cube's committed input cells.
//!
//! The commit history and open sandboxes are left out, so a package is small and holds only what
//! the model is now. `import_model` checks every entry's name before writing it (only the names
//! above, no folders, no links), then compiles it as `niisa compile` does.

use crate::load_data::safe_name;
use serde_json::Value;
use std::io::Read;
use std::path::{Path, PathBuf};

pub const SUFFIX: &str = ".niisa.tar.gz";
pub const MANIFEST: &str = "niisa-package.json";
pub const FORMAT: u64 = 1;
pub const FOLDER: &str = "packages";

/// A file name a package may have: one name (no folders), ending in .niisa.tar.gz.
pub fn good_file(name: &str) -> bool {
    safe_name(name) && !name.contains(['/', '\\']) && name.to_lowercase().ends_with(SUFFIX) && name.len() > SUFFIX.len()
}

/// The default file name for a model's package.
pub fn default_file(model: &str, version: u64) -> String {
    format!("{model} v{version}{SUFFIX}")
}

/// An entry a package may hold.
fn good_entry(path: &str) -> bool {
    if path == MANIFEST || path == "model.json" {
        return true;
    }
    match path.strip_prefix("data/") {
        Some(f) => !f.is_empty() && !f.contains(['/', '\\']) && f != "." && f != ".." && !f.starts_with('.') && f.to_lowercase().ends_with(".csv"),
        None => false,
    }
}

/// Writes the model directory `dir` (model.json and data/) with `manifest` as the package `file`:
/// first to a temporary file beside it, then renamed, so a half-written package is never seen.
/// Returns its size in bytes.
pub fn pack(dir: &Path, manifest: &Value, file: &Path) -> Result<u64, String> {
    let tmp = file.with_file_name(format!(".{}.tmp", file.file_name().unwrap_or_default().to_string_lossy()));
    let out = std::fs::File::create(&tmp).map_err(|e| format!("{}: {e}", tmp.display()))?;
    let gz = flate2::write::GzEncoder::new(std::io::BufWriter::with_capacity(1 << 22, out), flate2::Compression::default());
    let mut tar = tar::Builder::new(gz);
    tar.mode(tar::HeaderMode::Deterministic);
    let add = |tar: &mut tar::Builder<_>, name: &str, bytes: &[u8]| -> Result<(), String> {
        let mut h = tar::Header::new_ustar();
        h.set_size(bytes.len() as u64);
        h.set_mode(0o644);
        h.set_entry_type(tar::EntryType::Regular);
        tar.append_data(&mut h, name, bytes).map_err(|e| format!("{name}: {e}"))
    };
    let body = (|| -> Result<(), String> {
        add(&mut tar, MANIFEST, (serde_json::to_string_pretty(manifest).unwrap() + "\n").as_bytes())?;
        add(&mut tar, "model.json", &std::fs::read(dir.join("model.json")).map_err(|e| e.to_string())?)?;
        let mut files: Vec<PathBuf> = std::fs::read_dir(dir.join("data")).map_err(|e| e.to_string())?
            .filter_map(|e| e.ok().map(|e| e.path())).filter(|p| p.extension().is_some_and(|x| x == "csv")).collect();
        files.sort();
        for p in files {
            let name = format!("data/{}", p.file_name().unwrap().to_string_lossy());
            let mut h = tar::Header::new_ustar();
            let f = std::fs::File::open(&p).map_err(|e| format!("{}: {e}", p.display()))?;
            h.set_size(f.metadata().map_err(|e| e.to_string())?.len());
            h.set_mode(0o644);
            h.set_entry_type(tar::EntryType::Regular);
            tar.append_data(&mut h, &name, f).map_err(|e| format!("{name}: {e}"))?;
        }
        let gz = tar.into_inner().map_err(|e| e.to_string())?;
        let w = gz.finish().map_err(|e| e.to_string())?;
        let f = w.into_inner().map_err(|e| e.to_string())?;
        f.sync_all().map_err(|e| e.to_string())
    })();
    if let Err(e) = body.and_then(|_| crate::persist::move_dir(&tmp, file)) {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    Ok(std::fs::metadata(file).map(|m| m.len()).unwrap_or(0))
}

/// Unpacks the package `file` into the new directory `into` (model.json and data/), checking
/// every entry first, and returns its manifest.
pub fn unpack(file: &Path, into: &Path) -> Result<Value, String> {
    let f = std::fs::File::open(file).map_err(|e| format!("{}: {e}", file.display()))?;
    let mut tar = tar::Archive::new(flate2::read::GzDecoder::new(std::io::BufReader::with_capacity(1 << 22, f)));
    std::fs::create_dir_all(into.join("data")).map_err(|e| e.to_string())?;
    let mut manifest: Option<Value> = None;
    let mut model = false;
    for entry in tar.entries().map_err(|e| format!("not a package (a .tar.gz file): {e}"))? {
        let mut entry = entry.map_err(|e| format!("not a package (a .tar.gz file): {e}"))?;
        let path = entry.path().map_err(|e| e.to_string())?.to_string_lossy().to_string();
        let kind = entry.header().entry_type();
        if kind.is_dir() && (path == "data" || path == "data/") {
            continue;
        }
        if !kind.is_file() || !good_entry(&path) {
            return Err(format!("it holds '{path}', which a package does not (only {MANIFEST}, model.json and data/*.csv)"));
        }
        if path == MANIFEST {
            let mut text = String::new();
            entry.read_to_string(&mut text).map_err(|e| format!("{MANIFEST}: {e}"))?;
            manifest = Some(serde_json::from_str(&text).map_err(|e| format!("{MANIFEST}: {e}"))?);
            continue;
        }
        model |= path == "model.json";
        let out = into.join(&path);
        let mut w = std::fs::File::create(&out).map_err(|e| format!("{}: {e}", out.display()))?;
        std::io::copy(&mut entry, &mut w).map_err(|e| format!("{path}: {e}"))?;
    }
    // To the end of the file, where gzip's own checksum of it all is: a changed byte is an error.
    std::io::copy(&mut tar.into_inner(), &mut std::io::sink()).map_err(|e| format!("the package is damaged: {e}"))?;
    let manifest = manifest.ok_or_else(|| format!("it has no {MANIFEST}, so it is not a model package"))?;
    if !model {
        return Err("it has no model.json".into());
    }
    match manifest["format"].as_u64() {
        Some(FORMAT) => Ok(manifest),
        Some(n) => Err(format!("it is package format {n}; this niisa reads format {FORMAT}, so a newer niisa made it")),
        None => Err(format!("its {MANIFEST} has no format")),
    }
}
