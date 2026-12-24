// SPDX-License-Identifier: AGPL-3.0-only
//! `niisa repair DIR [--to-version N] [--apply]`: make a model open again, losing as little as
//! possible, for a person to run (agents cannot).
//!
//! DIR is a model's folder or its engine directory, or a models folder (each model needing it).
//! Without --apply it only says what it would do. With it, it first copies the model's folder to
//! `<models folder>/.repairs/<model>-<time>/`, then:
//!
//! - cuts a commit log that ends in a record cut short back to its last whole record;
//! - when the model does not open (a commit that fails to replay), or --to-version N asks, cuts
//!   the log after the latest version that opens (or N), and keeps the commits it takes out in
//!   `set_aside_commits.log` beside the copy, to replay once what broke them is fixed.
//!
//! The search for the version that opens runs on a scratch copy; the model's folder is changed
//! only once that version is known, and the new log is written whole and renamed into place. A
//! server must not hold the model (niisa stop first). Versions a checkpoint folded into the data
//! files cannot be taken out; a damaged model or state file cannot be rebuilt here (restore the
//! copy a backup holds).

use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::Instant;

const LOG: &str = "commits.log";

fn fail(msg: &str) -> ! {
    eprintln!("error: {msg}");
    std::process::exit(2);
}

/// The commit log as its lines (each with its newline), with each line's commit version if it is
/// a commit record, and the bytes of the whole records (a last line cut short is not whole).
struct Log {
    lines: Vec<(Vec<u8>, Option<u64>)>,
    whole: usize,
    /// What follows them.
    rest: Vec<u8>,
}

fn read_log(engine: &Path) -> Log {
    let bytes = std::fs::read(engine.join(LOG)).unwrap_or_default();
    let mut lines = Vec::new();
    let mut whole = 0;
    let mut start = 0;
    while start < bytes.len() {
        let end = bytes[start..].iter().position(|&b| b == b'\n').map(|i| start + i + 1);
        let Some(end) = end else { break }; // no newline: cut short
        let line = &bytes[start..end];
        // <json>\t<crc32 hex>\n, as persist.rs writes and reads it: a line that does not check is
        // where the log stops being read.
        let Some(tab) = line.iter().rposition(|&b| b == b'\t') else { break };
        let crc = std::str::from_utf8(&line[tab + 1..line.len() - 1]).ok().and_then(|h| u32::from_str_radix(h.trim(), 16).ok());
        if crc != Some(crate::persist::crc32(&line[..tab])) {
            break;
        }
        let Ok(rec) = serde_json::from_slice::<Value>(&line[..tab]) else { break };
        let v = if rec["kind"] == "commit" { rec["v"].as_u64() } else { None };
        lines.push((line.to_vec(), v));
        whole = end;
        start = end;
    }
    let rest = bytes[whole..].to_vec();
    Log { lines, whole, rest }
}

/// The log's lines up to and including commit `upto` (and any non-commit records before the next
/// commit), and the commit lines after it.
fn cut(log: &Log, upto: u64) -> (Vec<u8>, Vec<u8>, usize) {
    let mut kept = Vec::new();
    let mut aside = Vec::new();
    let mut n = 0;
    let mut past = false;
    for (line, v) in &log.lines {
        if v.is_some_and(|v| v > upto) {
            past = true;
        }
        if past {
            aside.extend_from_slice(line);
            n += usize::from(v.is_some());
        } else {
            kept.extend_from_slice(line);
        }
    }
    (kept, aside, n)
}

fn copy_dir(from: &Path, to: &Path) -> std::io::Result<u64> {
    std::fs::create_dir_all(to)?;
    let mut bytes = 0;
    for e in std::fs::read_dir(from)? {
        let e = e?;
        let (src, dst) = (e.path(), to.join(e.file_name()));
        if e.file_name() == "niisa.lock" || e.file_name() == "niisa.sock" {
            continue;
        }
        if e.file_type()?.is_dir() {
            bytes += copy_dir(&src, &dst)?;
        } else {
            bytes += std::fs::copy(&src, &dst)?;
        }
    }
    Ok(bytes)
}

/// Does the engine directory open (as a server would, in memory)?
fn opens(engine: &Path) -> Result<(), String> {
    let quiet = std::panic::take_hook();
    std::panic::set_hook(Box::new(|_| {}));
    let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| crate::open_model(engine, false)));
    std::panic::set_hook(quiet);
    match r {
        Ok(Ok(_)) => Ok(()),
        Ok(Err(e)) => Err(e),
        Err(p) => Err(format!("opening it failed inside niisa (a bug): {}",
                              p.downcast_ref::<String>().cloned().or_else(|| p.downcast_ref::<&str>().map(|s| s.to_string())).unwrap_or_default())),
    }
}

fn stamp() -> String {
    crate::log::now_iso().replace([':', '-'], "").replace('.', "").chars().take(15).collect()
}

/// One model: what is wrong and what repair does (or would do).
fn repair_one(engine: &Path, to_version: Option<u64>, apply: bool) -> Value {
    let t = Instant::now();
    let folder = if engine.file_name().is_some_and(|n| n == "engine") { engine.parent().unwrap_or(engine).to_path_buf() } else { engine.to_path_buf() };
    let name = folder.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let mut out = json!({"model": name, "folder": folder.display().to_string()});
    let cannot = |mut out: Value, why: String, fix: &str| {
        out["repairable"] = json!(false);
        out["problem"] = json!(why);
        out["fix"] = json!(fix);
        out
    };
    // A server holding it must stop first.
    {
        use std::os::unix::io::AsRawFd;
        if let Ok(f) = std::fs::File::open(engine.join("niisa.lock")) {
            let busy = unsafe { libc::flock(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) != 0 };
            if busy {
                return cannot(out, "A running niisa server (or load or compile) holds this model.".into(),
                              "Stop it first (niisa stop on the models folder), then repair, then start it again.");
            }
        }
    }
    if engine.join(crate::persist::COMPILING).exists() {
        return cannot(out, crate::persist::whole(engine).err().unwrap_or_default(), "Compile the model again (niisa compile).");
    }
    if engine.join(crate::persist::RENAMING).exists() {
        if !apply {
            out["repairable"] = json!(true);
            out["actions"] = json!(["Finish renaming the model, which was cut short; nothing is lost. The server does this too when it starts."]);
            return out;
        }
        if let Err(e) = crate::persist::finish_rename(engine) {
            return cannot(out, format!("Its rename could not be finished: {e}"), "See the problem, then run this again.");
        }
    }
    for f in ["api.json", "model.json"] {
        if std::fs::read_to_string(engine.join(f)).ok().and_then(|t| serde_json::from_str::<Value>(&t).ok()).is_none() {
            return cannot(out, format!("{f} is missing or damaged; repair rebuilds only the commit log."),
                          "Restore the model's folder from a backup, or compile its model.json into it again (niisa compile).");
        }
    }
    let damaged = crate::integrity::scan(engine).damaged;
    if !damaged.is_empty() {
        return cannot(out, format!("{} of its data files {} damaged; repair rebuilds only the commit log. {}", damaged.len(),
                                   if damaged.len() == 1 { "is" } else { "are" }, damaged.join(" ")),
                      "Restore the model's folder from a backup; niisa check BACKUP --files says first whether the backup is whole.");
    }
    // Only the list of files is gone: made again from the files there (a person vouches for them).
    let relist = match crate::manifest::missing(engine) {
        Err(e) => return cannot(out, e, "Restore the model's folder from a backup."),
        Ok(m) if m == [crate::manifest::FILE] => true,
        Ok(m) if !m.is_empty() => return cannot(out, crate::manifest::problem(engine, &m), "Restore the model's folder from a backup; niisa check BACKUP --files says first whether the backup is whole."),
        Ok(_) => false,
    };
    let log = read_log(engine);
    // A last record written in full and damaged since stops a start (persist.rs); here it is set aside.
    let last_damaged = crate::persist::written_in_full(&log.rest);
    match crate::persist::recover(engine) {
        Err(_) if relist => {}
        Err(e) if !last_damaged || log.rest[..log.rest.len() - 1].contains(&b'\n') => return cannot(out, format!("The model's state cannot be read: {e}"), "Restore the model's folder from a backup."),
        _ => {}
    }
    let floor = crate::segments::confirmed(engine);
    let log_len = std::fs::metadata(engine.join(LOG)).map(|m| m.len() as usize).unwrap_or(0);
    let versions: Vec<u64> = log.lines.iter().filter_map(|(_, v)| *v).filter(|v| *v > floor).collect();
    let latest = versions.last().copied().unwrap_or(floor);
    out["version"] = json!(latest);
    out["checkpoint_version"] = json!(floor);
    let mut actions: Vec<String> = Vec::new();
    if relist {
        actions.push("Make the list of the model's data files (files.json) again from the files there. niisa cannot tell whether others are missing too: do this only if the folder is otherwise whole.".into());
    }
    if log.whole < log_len {
        actions.push(if last_damaged {
            format!("Take out the commit log's last record ({} bytes), which is damaged. It was written in full, so it may hold a commit that was acknowledged: after this, that commit's changes are only in a backup, if you have one. The copy of the folder keeps the damaged record.", log_len - log.whole)
        } else {
            format!("Cut the commit log's last {} bytes, a record cut short; no acknowledged commit is lost.", log_len - log.whole)
        });
    }
    // A scratch copy to try versions in.
    let repairs = folder.parent().unwrap_or(&folder).join(".repairs");
    let scratch = repairs.join(format!(".scratch-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&scratch);
    if let Err(e) = copy_dir(engine, &scratch) {
        return cannot(out, format!("Could not make a scratch copy in {}: {e}", repairs.display()), "Free some disk space, or check the folder's permissions.");
    }
    if relist {
        if let Err(e) = crate::manifest::start(&scratch, true) {
            let _ = std::fs::remove_dir_all(&scratch);
            return cannot(out, format!("Could not write to the scratch copy: {e}"), "Free some disk space and run again.");
        }
    }
    let try_at = |upto: u64| -> Result<(), String> {
        let (kept, _, _) = cut(&log, upto);
        std::fs::write(scratch.join(LOG), kept).map_err(|e| e.to_string())?;
        opens(&scratch)
    };
    let target = match to_version {
        Some(n) if n < floor => {
            let _ = std::fs::remove_dir_all(&scratch);
            return cannot(out, format!("Version {n} is before the checkpoint at version {floor}, which folded it into the data files."),
                          &format!("Ask for version {floor} or later, or restore an older backup."));
        }
        Some(n) if n > latest => {
            let _ = std::fs::remove_dir_all(&scratch);
            return cannot(out, format!("The model is at version {latest}; there is no version {n}."), "Ask for an earlier version, or leave --to-version out.");
        }
        Some(n) => match try_at(n) {
            Ok(()) => n,
            Err(e) => {
                let _ = std::fs::remove_dir_all(&scratch);
                return cannot(out, format!("Version {n} does not open either: {e}"), "Ask for an earlier version, or leave --to-version out to find the latest that opens.");
            }
        },
        None => match try_at(latest) {
            Ok(()) => latest,
            Err(first) => {
                out["open_problem"] = json!(first);
                let mut found = None;
                for &v in versions.iter().rev().skip(1).chain(std::iter::once(&floor)) {
                    if try_at(v).is_ok() {
                        found = Some(v);
                        break;
                    }
                }
                match found {
                    Some(v) => v,
                    None => {
                        let _ = std::fs::remove_dir_all(&scratch);
                        return cannot(out, format!("No version since the checkpoint ({floor}) opens: {first}"),
                                      "Restore the model's folder from a backup; this needs a look by hand.");
                    }
                }
            }
        },
    };
    let _ = std::fs::remove_dir_all(&scratch);
    let _ = std::fs::remove_dir(&repairs); // only if empty: a plan leaves nothing behind
    let (kept, aside, n_aside) = cut(&log, target);
    if n_aside > 0 {
        actions.push(format!("Open the model at version {target}, setting aside the {n_aside} commit{} after it (versions {}..{latest}) in a file kept with the copy.",
                             if n_aside == 1 { "" } else { "s" }, target + 1));
    }
    out["repairable"] = json!(true);
    out["opens_at"] = json!(target);
    out["actions"] = json!(actions);
    if actions.is_empty() {
        out["note"] = json!("Nothing to repair: the model opens at its latest version and its log is whole.");
        return out;
    }
    if !apply {
        out["note"] = json!("Nothing was changed. Run again with --apply to do this (the model's folder is copied aside first).");
        return out;
    }
    // Copy the model's folder aside, then write the new log whole and rename it into place.
    let copy = repairs.join(format!("{name}-{}", stamp()));
    let bytes = match copy_dir(&folder, &copy) {
        Ok(b) => b,
        Err(e) => return cannot(out, format!("Could not copy the model's folder to {}: {e}; nothing was changed.", copy.display()), "Free some disk space and run again."),
    };
    if n_aside > 0 {
        if let Err(e) = std::fs::write(copy.join("set_aside_commits.log"), &aside) {
            return cannot(out, format!("Could not keep the set-aside commits: {e}; nothing was changed."), "Free some disk space and run again.");
        }
    }
    let tmp = engine.join("commits.log.repair");
    if let Err(e) = std::fs::write(&tmp, &kept).and_then(|_| std::fs::File::open(&tmp)?.sync_all()).and_then(|_| std::fs::rename(&tmp, engine.join(LOG))) {
        return cannot(out, format!("Could not write the repaired log: {e}. The model's folder is unchanged; its copy is in {}.", copy.display()), "Check disk space and permissions, then run again.");
    }
    if relist {
        if let Err(e) = crate::manifest::start(engine, true) {
            return cannot(out, format!("Could not write the list of files: {e}. A copy of the model's folder is in {}.", copy.display()), "Check disk space and permissions, then run again.");
        }
    }
    out["copy"] = json!(copy.display().to_string());
    out["copy_bytes"] = json!(bytes);
    if n_aside > 0 {
        out["set_aside"] = json!(copy.join("set_aside_commits.log").display().to_string());
    }
    out["opens_now"] = json!(opens(engine).is_ok());
    out["seconds"] = json!((t.elapsed().as_secs_f64() * 10.0).round() / 10.0);
    out["note"] = json!("Repaired. Start the server again; niisa check confirms.");
    out
}

pub fn main(args: &[String]) -> ! {
    let Some(dir) = args.get(2).filter(|a| !a.starts_with("--")).map(PathBuf::from) else {
        fail("usage: niisa repair DIR [--to-version N] [--apply]  (DIR: a model's folder, its engine directory, or a models folder)");
    };
    let apply = args.iter().any(|a| a == "--apply");
    let to_version = args.windows(2).find(|w| w[0] == "--to-version")
        .map(|w| w[1].parse::<u64>().unwrap_or_else(|_| fail("--to-version takes a version number")));
    let engines: Vec<PathBuf> = if dir.join("api.json").exists() || dir.join(LOG).exists() {
        vec![dir.clone()]
    } else if dir.join("engine").is_dir() {
        vec![dir.join("engine")]
    } else {
        if to_version.is_some() {
            fail("--to-version names a version of one model: give that model's folder");
        }
        let mut v: Vec<PathBuf> = std::fs::read_dir(&dir).into_iter().flatten().filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.join("engine").is_dir() && !p.file_name().is_some_and(|n| n.to_string_lossy().starts_with('.')))
            .map(|p| p.join("engine")).collect();
        v.sort();
        v
    };
    if engines.is_empty() {
        fail(&format!("{} holds no model", dir.display()));
    }
    let reports: Vec<Value> = engines.iter().map(|e| repair_one(e, to_version, apply)).collect();
    let unrepairable = reports.iter().filter(|r| r["repairable"] == false).count();
    println!("{}", serde_json::to_string_pretty(&json!({"applied": apply, "models": reports})).unwrap());
    std::process::exit(if unrepairable == 0 { 0 } else { 1 })
}
