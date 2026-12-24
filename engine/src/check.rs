// SPDX-License-Identifier: AGPL-3.0-only
//! `niisa check DIR`: what is wrong with a model, changing nothing.
//!
//! DIR is a models folder (every model in it is checked, and the links between them), a model's
//! folder, or its engine directory. For each model: its files are read (the compiled model, its
//! document, its state), its commit log is read through to its last whole record, and the model
//! is opened in memory, replaying every commit, as a server would open it (but without its lock,
//! and writing nothing). Then the links between the models are filled. Findings come as
//! errors (the model cannot be served), warnings (it can, but something needs attention) and
//! notes, each with what to do. Exit status 0 when there is no error, 1 otherwise.
//!
//! Every data file is checked against its checksum (integrity.rs), and every damaged one named.
//! `--files` stops there: the files and the commit log, without opening the model, so a large
//! model or a backup is checked in the time it takes to read it.

use crate::hub::{Hub, Opts};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::Instant;

/// A commit log this large makes every start slow: a checkpoint folds it into the data files.
const BIG_LOG: u64 = 32 << 20;

fn finding(level: &str, what: String, fix: &str) -> Value {
    json!({"level": level, "what": what, "fix": fix})
}

/// Is another process holding the directory's lock? Tested without taking it for long and
/// without creating the lock file.
fn in_use(engine: &Path) -> bool {
    use std::os::unix::io::AsRawFd;
    let Ok(f) = std::fs::File::open(engine.join("niisa.lock")) else { return false };
    let fd = f.as_raw_fd();
    unsafe {
        if libc::flock(fd, libc::LOCK_SH | libc::LOCK_NB) != 0 {
            return true;
        }
        libc::flock(fd, libc::LOCK_UN);
    }
    false
}

/// The files of one model's engine directory and its commit log, read only.
fn files(engine: &Path) -> (Value, Vec<Value>) {
    let mut found = Vec::new();
    let mut facts = json!({"folder": engine.display().to_string()});
    for (name, needed) in [("api.json", true), ("model.json", true), ("source.json", false), ("state.json", false)] {
        let path = engine.join(name);
        match std::fs::read_to_string(&path) {
            Ok(text) => {
                if let Err(e) = serde_json::from_str::<Value>(&text) {
                    found.push(finding("error", format!("{name} is damaged: {e}"),
                                       "Restore the folder from a backup, or compile the model's model.json into it again; niisa repair rebuilds only the commit log."));
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound && !needed => {}
            Err(e) => found.push(finding("error", format!("{name} cannot be read: {e}"), "Check that the folder is complete and readable, or restore it from a backup.")),
        }
    }
    let scan = crate::integrity::scan(engine);
    let recovered = crate::persist::recover(engine);
    let mut missing = crate::manifest::missing(engine).unwrap_or_default(); // a damaged list is in the scan
    if let Ok(r) = &recovered {
        missing.extend(r.doc.loads.iter().filter_map(|d| d["file"].as_str()).filter(|f| !engine.join(f).exists()).map(String::from));
    }
    facts["files"] = json!({"checked": scan.checked, "without_checksum": scan.unsealed, "damaged": scan.damaged.len(), "missing": missing.len()});
    if !missing.is_empty() {
        found.push(finding("error", crate::manifest::problem(engine, &missing), "Restore the model's folder from a backup (check the backup the same way first)."));
    }
    for problem in scan.damaged {
        found.push(finding("error", problem, "Restore the model's folder from a backup (check the backup the same way first); niisa repair rebuilds only the commit log."));
    }
    if in_use(engine) {
        facts["in_use"] = json!(true);
        found.push(finding("note", "A running niisa server holds this model; this check opened a copy in memory.".into(),
                           "Nothing to do. To change files by hand, stop the server first (niisa stop)."));
    }
    match recovered {
        Ok(r) => {
            facts["version"] = json!(r.doc.version);
            facts["commits_in_log"] = json!(r.records.iter().filter(|x| x["kind"] == "commit").count());
            facts["log_bytes"] = json!(r.log_len);
            if r.log_good < r.log_len {
                found.push(finding("warning", format!("The commit log ends with {} bytes that are not a whole record (a write cut short). \
They are left out when the model opens, so the last commit before them is the model's version.", r.log_len - r.log_good),
                                   "Nothing is lost that was acknowledged; each start leaves them out. niisa repair cuts them off (stop the server, run it with --apply)."));
            }
            if r.log_len > BIG_LOG {
                found.push(finding("note", format!("The commit log holds {:.0} MB, replayed in full at every start.", r.log_len as f64 / 1048576.0),
                                   "A checkpoint folds it into the data files: stop the server, run niisa checkpoint on this engine directory, start it again."));
            }
        }
        // A damaged file above already explains a state that no longer matches it.
        Err(_) if found.iter().any(|f| f["level"] == "error") => {}
        Err(e) => found.push(finding("error", format!("The commit log or state cannot be read: {e}"),
                                     "Restore the folder from a backup. If only the log's last record is damaged, niisa repair can set it aside (stop the server first; it says what it would do, --apply does it).")),
    }
    (facts, found)
}

/// The models a DIR names: (engine directory, name) for each, and whether DIR is a models folder.
fn models_of(dir: &Path) -> (Vec<(PathBuf, String)>, bool) {
    let name_of = |engine: &Path| {
        std::fs::read_to_string(engine.join("api.json")).ok().and_then(|t| serde_json::from_str::<Value>(&t).ok())
            .and_then(|v| v["name"].as_str().map(String::from))
            .unwrap_or_else(|| engine.parent().and_then(|p| p.file_name()).map(|n| n.to_string_lossy().into_owned()).unwrap_or_default())
    };
    for engine in [dir.to_path_buf(), dir.join("engine")] {
        if engine.join("api.json").exists() || engine.join("commits.log").exists() {
            let name = name_of(&engine);
            return (vec![(engine, name)], false);
        }
    }
    let mut dirs: Vec<PathBuf> = std::fs::read_dir(dir).into_iter().flatten().filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.join("engine").is_dir() && !p.file_name().is_some_and(|n| n.to_string_lossy().starts_with('.'))).collect();
    dirs.sort();
    (dirs.into_iter().map(|d| { let e = d.join("engine"); let n = name_of(&e); (e, n) }).collect(), true)
}

pub fn main(args: &[String]) -> ! {
    let files_only = args.iter().skip(2).any(|a| a == "--files");
    let Some(dir) = args.iter().skip(2).find(|a| !a.starts_with("--")).map(PathBuf::from) else {
        eprintln!("usage: niisa check DIR [--files] (DIR: a models folder, a model's folder, or its engine directory; --files: that the files are all there, their checksums and the commit log only, without opening the model)");
        std::process::exit(2);
    };
    let t = Instant::now();
    let (models, folder) = models_of(&dir);
    if models.is_empty() {
        eprintln!("error: {} holds no model (no engine directory)", dir.display());
        std::process::exit(2);
    }
    let mut reports: Vec<Value> = Vec::new();
    for (engine, name) in &models {
        let (mut facts, found) = files(engine);
        facts["model"] = json!(name);
        facts["findings"] = json!(found);
        reports.push(facts);
    }
    if files_only {
        answer(reports, Value::Null, t);
    }
    // Open them all in memory, as a server would (a model that fails is set aside), and fill the links.
    let mut links = Value::Null;
    let opened = if folder {
        Hub::folder_with(&dir, false, Opts::default()).map_err(|e| e.to_string())
    } else {
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| crate::open_model(&models[0].0, false)))
            .map_err(|_| "opening it failed inside niisa (a bug)".to_string())
            .and_then(|r| r)
            .map(|slot| Hub::single(slot, models[0].0.clone(), false))
    };
    match opened {
        Ok(mut hub) => {
            let unavailable = hub.unavailable_list();
            for r in reports.iter_mut() {
                let name = r["model"].as_str().unwrap_or_default().to_string();
                let found = r["findings"].as_array_mut().unwrap();
                if let Some(u) = unavailable.iter().find(|u| u["name"] == name.as_str()) {
                    found.push(finding("error", format!("The model does not open: {}", u["problem"].as_str().unwrap_or_default()),
                                       "The other models can be served without it (a server sets it aside). niisa repair opens it at the latest version that replays, keeping the later commits aside (stop the server first; it says what it would do, --apply does it)."));
                }
            }
            for (name, problems) in hub.name_problems() {
                let Some(r) = reports.iter_mut().find(|r| r["model"] == name.as_str()) else { continue };
                r["opens"] = json!(true);
                if problems.is_empty() {
                    continue;
                }
                // One warning per rule broken (they share a fix), naming the first few.
                let mut by_fix: Vec<(String, Vec<String>)> = Vec::new();
                for (problem, fix) in problems {
                    match by_fix.iter_mut().find(|(f, _)| *f == fix) {
                        Some((_, list)) => list.push(problem),
                        None => by_fix.push((fix, vec![problem])),
                    }
                }
                let found = r["findings"].as_array_mut().unwrap();
                for (fix, list) in by_fix {
                    let more = if list.len() > 3 { format!(" ({} more like it)", list.len() - 3) } else { String::new() };
                    found.push(finding("warning", format!("{} name{} the naming rules refuse for new names: {}{more}", list.len(),
                                                          if list.len() == 1 { "" } else { "s" }, list[..list.len().min(3)].join(" ")),
                                       &format!("They keep working; new names like them are refused. {fix}")));
                }
            }
            if folder {
                links = match hub.links_problem() {
                    None => json!({"filled": true}),
                    Some(p) => json!({"filled": false, "problem": p,
                                      "fix": "The models are served all the same, with this link empty: change the link (save_link) or what it names."}),
                };
            }
        }
        Err(e) => {
            for r in reports.iter_mut() {
                r["findings"].as_array_mut().unwrap().push(finding("error", format!("The model does not open: {e}"),
                    "niisa repair opens it at the latest version that replays, keeping the later commits aside (stop the server first; it says what it would do, --apply does it)."));
            }
        }
    }
    answer(reports, links, t)
}

fn answer(reports: Vec<Value>, links: Value, t: Instant) -> ! {
    let count = |level: &str| reports.iter().map(|r| r["findings"].as_array().unwrap().iter().filter(|f| f["level"] == level).count()).sum::<usize>()
        + usize::from(level == "error" && links["filled"] == false);
    let (errors, warnings) = (count("error"), count("warning"));
    let mut out = json!({"ok": errors == 0, "errors": errors, "warnings": warnings, "models": reports,
                         "seconds": (t.elapsed().as_secs_f64() * 10.0).round() / 10.0});
    if !links.is_null() {
        out["links"] = links;
    }
    println!("{}", serde_json::to_string_pretty(&out).unwrap());
    std::process::exit(if errors == 0 { 0 } else { 1 })
}
