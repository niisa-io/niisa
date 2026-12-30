// SPDX-License-Identifier: AGPL-3.0-only
//! The server log (stage plan, Logging part 1): events as JSON lines in a file, on by default.
//!
//! Every event has the same envelope: `v` (the event schema version), `ts` (UTC, ISO 8601 with
//! milliseconds), `level`, `kind`, `run` (this server run's id), `pid`, and fields per kind.
//! Kinds: startup, previous_run_ended_uncleanly, recovery, serving, commit, refused, slow_call,
//! internal_error, panic, checkpoint, checkpoint_failed, commits_discarded, loaded, fatal, memory,
//! shutdown. See docs/logging.md. The server and the commands that change an engine directory
//! (load, checkpoint, compile) share one log; each run ends with `shutdown` or `fatal`.
//!
//! The file is `<engine dir>/logs/niisa.log` (`--log-dir` to move it), rotated by size into
//! niisa.log.1 .. niisa.log.N. Logging never stops the server: a failed write is counted and
//! reported once on stderr. Part 2 adds configurable sinks (OpenTelemetry) behind the same events.

use serde_json::{json, Map, Value};
use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

pub const SCHEMA: u32 = 1;
const FILE: &str = "niisa.log";
const MAX_BYTES: u64 = 10 << 20;
const KEEP: usize = 5;

#[derive(Clone, Copy, PartialEq, PartialOrd, Debug)]
pub enum Level {
    Debug,
    Info,
    Warn,
    Error,
}

impl Level {
    pub fn parse(s: &str) -> Option<Level> {
        match s.to_ascii_lowercase().as_str() {
            "debug" => Some(Level::Debug),
            "info" => Some(Level::Info),
            "warn" | "warning" => Some(Level::Warn),
            "error" => Some(Level::Error),
            _ => None,
        }
    }
    fn word(self) -> &'static str {
        match self {
            Level::Debug => "debug",
            Level::Info => "info",
            Level::Warn => "warn",
            Level::Error => "error",
        }
    }
}

struct Sink {
    dir: PathBuf,
    file: Option<File>,
    bytes: u64,
    max_bytes: u64,
    keep: usize,
    failed: u64,
}

struct Logger {
    level: Level,
    run: String,
    sink: Mutex<Sink>,
}

static LOGGER: OnceLock<Logger> = OnceLock::new();

/// This run's id: 16 hex digits from the start time and the process id.
fn run_id() -> String {
    let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
    let mut x = (nanos as u64) ^ ((std::process::id() as u64) << 32) ^ 0x9E37_79B9_7F4A_7C15;
    // splitmix64, so runs started close together still differ in every digit
    x = (x ^ (x >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    format!("{:016x}", x ^ (x >> 31))
}

/// UTC time as ISO 8601 with milliseconds, without a date library.
pub fn now_iso() -> String {
    let d = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
    iso(d.as_secs() as i64, d.subsec_millis())
}

/// The time `secs` seconds ago, as now_iso writes times (they compare as text).
pub fn iso_ago(secs: f64) -> String {
    let d = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64() - secs.max(0.0);
    iso(d.floor() as i64, ((d - d.floor()) * 1000.0) as u32)
}

pub(crate) fn iso(secs: i64, millis: u32) -> String {
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    // Howard Hinnant's civil_from_days
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!("{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{millis:03}Z", rem / 3600, rem % 3600 / 60, rem % 60)
}

/// Start logging to `dir` (created if needed). Returns this run's id. Before any event is
/// written, looks at the end of the current file: a run that started and never logged
/// `shutdown` ended uncleanly (killed, crashed, or lost power).
pub fn init(dir: &Path, level: Level) -> String {
    let run = run_id();
    let max_bytes = std::env::var("NIISA_LOG_MAX_BYTES").ok().and_then(|v| v.parse().ok()).unwrap_or(MAX_BYTES);
    let previous = last_run(&dir.join(FILE));
    let sink = Sink { dir: dir.to_path_buf(), file: None, bytes: 0, max_bytes, keep: KEEP, failed: 0 };
    if LOGGER.set(Logger { level, run: run.clone(), sink: Mutex::new(sink) }).is_err() {
        return LOGGER.get().unwrap().run.clone();
    }
    install_panic_hook();
    if let Some((prev_run, last_kind, last_ts)) = previous {
        if last_kind != "shutdown" && last_kind != "fatal" {
            event(Level::Warn, "previous_run_ended_uncleanly", json!({"previous_run": prev_run, "last_event": last_kind, "last_event_ts": last_ts}));
        }
    }
    run
}

/// The run id, kind and time of the last event in a log file, reading only its end.
fn last_run(path: &Path) -> Option<(String, String, String)> {
    let mut f = File::open(path).ok()?;
    let len = f.metadata().ok()?.len();
    f.seek(SeekFrom::Start(len.saturating_sub(64 << 10))).ok()?;
    let mut last = None;
    for line in BufReader::new(f).lines().map_while(Result::ok) {
        if let Ok(v) = serde_json::from_str::<Value>(&line) {
            if let (Some(r), Some(k)) = (v["run"].as_str(), v["kind"].as_str()) {
                last = Some((r.to_string(), k.to_string(), v["ts"].as_str().unwrap_or("").to_string()));
            }
        }
    }
    last
}

pub fn enabled(level: Level) -> bool {
    LOGGER.get().is_some_and(|l| level >= l.level)
}

pub fn started() -> bool {
    LOGGER.get().is_some()
}

pub fn run() -> Option<&'static str> {
    LOGGER.get().map(|l| l.run.as_str())
}

/// Write one event. `fields` is an object of the kind's fields (anything else is put under
/// "detail"). A no-op before `init` or below the level.
pub fn event(level: Level, kind: &str, fields: Value) {
    let Some(l) = LOGGER.get() else { return };
    if level < l.level {
        return;
    }
    let mut m = Map::new();
    m.insert("v".into(), json!(SCHEMA));
    m.insert("ts".into(), json!(now_iso()));
    m.insert("level".into(), json!(level.word()));
    m.insert("kind".into(), json!(kind));
    m.insert("run".into(), json!(l.run));
    m.insert("pid".into(), json!(std::process::id()));
    match fields {
        Value::Object(f) => m.extend(f),
        Value::Null => {}
        other => {
            m.insert("detail".into(), other);
        }
    }
    let line = format!("{}\n", Value::Object(m));
    let mut s = l.sink.lock().unwrap_or_else(|p| p.into_inner());
    if let Err(e) = s.write(line.as_bytes()) {
        s.failed += 1;
        if s.failed == 1 {
            eprintln!("niisa: log not written ({}): {e}", s.dir.display());
        }
    }
}

impl Sink {
    fn open(&mut self) -> std::io::Result<()> {
        std::fs::create_dir_all(&self.dir)?;
        let f = OpenOptions::new().create(true).append(true).open(self.dir.join(FILE))?;
        self.bytes = f.metadata()?.len();
        self.file = Some(f);
        Ok(())
    }

    fn rotate(&mut self) -> std::io::Result<()> {
        self.file = None;
        let name = |i: usize| self.dir.join(if i == 0 { FILE.to_string() } else { format!("{FILE}.{i}") });
        let _ = std::fs::remove_file(name(self.keep));
        for i in (0..self.keep).rev() {
            if name(i).exists() {
                std::fs::rename(name(i), name(i + 1))?;
            }
        }
        self.open()
    }

    fn write(&mut self, bytes: &[u8]) -> std::io::Result<()> {
        if self.file.is_none() {
            self.open()?;
        }
        if self.bytes > 0 && self.bytes + bytes.len() as u64 > self.max_bytes {
            self.rotate()?;
        }
        self.file.as_mut().unwrap().write_all(bytes)?;
        self.bytes += bytes.len() as u64;
        Ok(())
    }
}

/// Log every panic with where it happened, then let the default hook print it as before. Panics
/// inside a tool call are also caught and answered as internal errors (server.rs); this adds the
/// location, and catches the ones outside a call.
fn install_panic_hook() {
    let default = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        let message = info.payload().downcast_ref::<String>().cloned()
            .or_else(|| info.payload().downcast_ref::<&str>().map(|s| s.to_string()))
            .unwrap_or_else(|| "panic".into());
        let location = info.location().map(|l| format!("{}:{}", l.file(), l.line()));
        event(Level::Error, "panic", json!({"message": message, "location": location,
                                             "thread": std::thread::current().name().unwrap_or("unnamed")}));
        default(info);
    }));
}

const STOP_SIGNALS: [(libc::c_int, &str); 3] = [(libc::SIGTERM, "SIGTERM"), (libc::SIGINT, "SIGINT"), (libc::SIGHUP, "SIGHUP")];

fn stop_set() -> libc::sigset_t {
    unsafe {
        let mut set: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        for (s, _) in STOP_SIGNALS {
            libc::sigaddset(&mut set, s);
        }
        set
    }
}

/// Block the stop signals in this thread and every thread started after it. Call first in main,
/// before any thread exists, so only `watch_stop_signals`'s thread receives them.
pub fn block_stop_signals() {
    let set = stop_set();
    unsafe {
        libc::pthread_sigmask(libc::SIG_BLOCK, &set, std::ptr::null_mut());
    }
}

/// Held (shared) by the server while it answers a call (server.rs), so a stop signal waits for the
/// calls in flight to finish and their answers to be written (for NIISA_STOP_GRACE_SECS, 10 by
/// default). Calls answered side by side (shared reads) all hold it.
pub static IN_CALL: std::sync::RwLock<()> = std::sync::RwLock::new(());

/// A thread that waits for SIGTERM, SIGINT or SIGHUP, lets the call in flight finish (its commit,
/// if any, is synced to the commit log and answered), logs `shutdown` with the signal and exits 0.
/// Every acknowledged commit is already on disk; open sandboxes are discarded, as on any stop.
pub fn watch_stop_signals() {
    std::thread::Builder::new()
        .name("signals".into())
        .spawn(|| {
            let set = stop_set();
            let mut sig: libc::c_int = 0;
            if unsafe { libc::sigwait(&set, &mut sig) } != 0 {
                return;
            }
            let name = STOP_SIGNALS.iter().find(|(s, _)| *s == sig).map_or("signal", |(_, n)| n);
            // Wait for the call in flight to finish and answer, but not for ever: a call that
            // runs on (a runaway rule) would otherwise leave only SIGKILL. Stopping mid-call is
            // as safe as a crash: a commit cut short is one that never finished (persist.rs).
            let grace = std::env::var("NIISA_STOP_GRACE_SECS").ok().and_then(|s| s.parse::<f64>().ok()).unwrap_or(10.0);
            let until = std::time::Instant::now() + std::time::Duration::from_secs_f64(grace.max(0.0));
            let mut held = None;
            loop {
                match IN_CALL.try_write() {
                    Ok(g) => held = Some(g),
                    Err(std::sync::TryLockError::Poisoned(p)) => held = Some(p.into_inner()),
                    Err(std::sync::TryLockError::WouldBlock) if std::time::Instant::now() < until => {
                        std::thread::sleep(std::time::Duration::from_millis(50));
                        continue;
                    }
                    Err(std::sync::TryLockError::WouldBlock) => {}
                }
                break;
            }
            let mut fields = json!({"reason": "signal", "signal": name});
            if held.is_none() {
                fields["abandoned_call"] = json!(true); // still running after the grace period
            }
            event(Level::Info, "shutdown", fields);
            // _exit, not exit: exit's clean-up can deadlock against other threads mid-work (seen
            // as a stop that never ended under load). Answers and log lines are written unbuffered,
            // and every acknowledged commit is already synced, so nothing is left to flush.
            unsafe { libc::_exit(0) }
        })
        .expect("a signal thread");
}

/// Log `memory` every `every` seconds from a background thread, for as long as the process runs.
pub fn start_memory_events(every: u64) {
    if LOGGER.get().is_none() || every == 0 {
        return;
    }
    std::thread::spawn(move || loop {
        std::thread::sleep(std::time::Duration::from_secs(every));
        event(Level::Info, "memory", json!({"max_rss_mb": (crate::engine::max_rss_bytes() as f64 / 1e4).round() / 100.0}));
    });
}

/// Arguments for an event, cut to `max` characters of JSON so one large call cannot flood the log.
pub fn capped(v: &Value, max: usize) -> Value {
    let text = v.to_string();
    if text.len() <= max {
        return v.clone();
    }
    let mut cut = max;
    while !text.is_char_boundary(cut) {
        cut -= 1;
    }
    json!({"truncated": true, "chars": text.len(), "start": &text[..cut]})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn iso_dates() {
        assert_eq!(iso(0, 0), "1970-01-01T00:00:00.000Z");
        assert_eq!(iso(951_782_400, 5), "2000-02-29T00:00:00.005Z");
        assert_eq!(iso(1_794_745_238, 123), "2026-11-15T12:20:38.123Z");
    }

    #[test]
    fn levels_order() {
        assert!(Level::Error > Level::Warn && Level::Warn > Level::Info && Level::Info > Level::Debug);
        assert_eq!(Level::parse("WARNING"), Some(Level::Warn));
        assert_eq!(Level::parse("loud"), None);
    }
}

/// The kinds that make up a server's start, step by step (server_log startup: true).
const STARTUP_KINDS: [&str; 10] = ["previous_run_ended_uncleanly", "startup", "recovery", "serving", "start_phases", "model_unavailable", "model_left_out",
                                   "links_filled", "links_not_filled", "ready"];

/// The server_log tool and the Explorer's Logs view: this server's log, newest first (a start's
/// steps oldest first), filtered, without call arguments. Reads the current file and, if more
/// are wanted, the one rotated before it.
pub fn read(args: &Map<String, Value>) -> Value {
    let Some(l) = LOGGER.get() else {
        return json!({"events": [], "note": "This server keeps no log (--log-level off)."});
    };
    let dir = l.sink.lock().unwrap_or_else(|p| p.into_inner()).dir.clone();
    let s = |k: &str| args.get(k).and_then(Value::as_str).filter(|v| !v.is_empty()).map(str::to_lowercase);
    let min = s("level").and_then(|v| Level::parse(&v)).unwrap_or(Level::Debug);
    let (kind, model, tool, since) = (s("kind"), s("model"), s("tool"), args.get("since").and_then(Value::as_str).map(String::from));
    let until = args.get("until").and_then(Value::as_str).filter(|u| !u.is_empty()).map(String::from);
    // words that must all appear somewhere in the event, in any case
    let words: Vec<String> = s("text").map(|t| t.split_whitespace().map(String::from).collect()).unwrap_or_default();
    let startup = args.get("startup").and_then(Value::as_bool) == Some(true);
    let limit = args.get("limit").and_then(Value::as_u64).unwrap_or(50).clamp(1, 500) as usize;
    let rank = |w: &str| Level::parse(w).unwrap_or(Level::Debug);
    let mut events: Vec<Value> = Vec::new();
    let mut scanned = 0usize;
    'files: for name in [FILE.to_string(), format!("{FILE}.1")] {
        let Ok(text) = std::fs::read_to_string(dir.join(&name)) else { continue };
        for line in text.lines().rev() {
            scanned += 1;
            if !words.is_empty() {
                let lower = line.to_lowercase();
                if !words.iter().all(|w| lower.contains(w.as_str())) {
                    continue;
                }
            }
            let Ok(Value::Object(mut e)) = serde_json::from_str::<Value>(line) else { continue };
            let field = |k: &str| e.get(k).and_then(Value::as_str).unwrap_or("").to_lowercase();
            if startup {
                if e.get("run").and_then(Value::as_str) != Some(l.run.as_str()) {
                    continue;
                }
                if !STARTUP_KINDS.contains(&field("kind").as_str()) {
                    continue;
                }
            }
            if rank(&field("level")) < min
                || kind.as_ref().is_some_and(|k| !k.split(',').any(|k| k.trim() == field("kind")))
                || model.as_ref().is_some_and(|m| field("model") != *m)
                || tool.as_ref().is_some_and(|t| field("tool") != *t)
            {
                continue;
            }
            if until.as_ref().is_some_and(|u| e.get("ts").and_then(Value::as_str).is_some_and(|ts| ts > u.as_str())) {
                continue; // newer than asked
            }
            if since.as_ref().is_some_and(|t| e.get("ts").and_then(Value::as_str).is_some_and(|ts| ts < t.as_str())) {
                break 'files; // older than asked: the rest is older still
            }
            for k in ["arguments", "v", "pid"] {
                e.remove(k);
            }
            events.push(Value::Object(e));
            if events.len() >= limit {
                break 'files;
            }
        }
    }
    if startup {
        events.reverse();
    }
    json!({"events": events, "shown": events.len(), "lines_read": scanned, "run": l.run, "file": dir.join(FILE).display().to_string()})
}
