// SPDX-License-Identifier: AGPL-3.0-only
//! `niisa control`: a small page that is always there, even when the niisa server is not
//! (the user, Nov 30: "I have no visibility into the server status"). It shows whether the server
//! runs, what it is doing, its start-up options and its logs, and starts, stops and restarts it.
//! It owns the server: it starts it in a session of its own (control.rs `start_server`), and
//! starts it again if it stops without being asked to (at most three times in ten minutes).
//!
//! The options live in one file, `~/.local/niisa/control.json` (NIISA_CONTROL_CONFIG moves it),
//! which the page shows and edits, the Claude Desktop launcher reads (`niisa control start`), and
//! the login item starts the page from (`niisa control install`). The page listens on
//! 127.0.0.1 only and needs the Explorer's token, as the Explorer does.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const PAGE: &str = include_str!("control.html");
const AGENT: &str = "io.niisa.control";

fn home() -> PathBuf {
    PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into()))
}

/// `~/x` as a path.
fn expand(p: &str) -> PathBuf {
    match p.strip_prefix("~/") {
        Some(rest) => home().join(rest),
        None if p == "~" => home(),
        None => PathBuf::from(p),
    }
}

fn niisa_dir() -> PathBuf {
    home().join(".local/niisa")
}

pub fn config_path() -> PathBuf {
    std::env::var("NIISA_CONTROL_CONFIG").map(PathBuf::from).unwrap_or_else(|_| niisa_dir().join("control.json"))
}

/// The server's start-up options (control.json).
#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    /// The models folder the server serves (each model a folder holding engine/).
    pub models_folder: String,
    /// This page's port on 127.0.0.1.
    pub control_port: u16,
    /// Niisa Explorer's port on 127.0.0.1 (0: no Explorer).
    pub explorer_port: u16,
    /// debug, info, warn, error or off.
    pub log_level: String,
    /// Every model read only (for looking after a crash or a bad change).
    pub safe: bool,
    /// Open just these models (empty: all).
    pub only: Vec<String>,
    /// Open all but these models.
    pub skip: Vec<String>,
    /// More `niisa serve` options, as given on a command line.
    pub extra_args: Vec<String>,
    /// Start the server again when it stops without being asked to.
    pub auto_restart: bool,
    /// The Explorer's token (this page uses it too).
    pub token_file: String,
}

impl Default for Config {
    fn default() -> Config {
        Config {
            models_folder: "~/.local/niisa/models".into(),
            control_port: 8764,
            explorer_port: 8765,
            log_level: "debug".into(),
            safe: false,
            only: Vec::new(),
            skip: Vec::new(),
            extra_args: Vec::new(),
            auto_restart: true,
            token_file: "~/.local/niisa/ui.token".into(),
        }
    }
}

impl Config {
    pub fn load() -> Result<Config, String> {
        let path = config_path();
        match std::fs::read_to_string(&path) {
            Ok(text) => serde_json::from_str(&text).map_err(|e| format!("{}: {e}", path.display())),
            Err(_) => Ok(Config::default()),
        }
    }

    fn check(&self) -> Result<(), String> {
        if !["debug", "info", "warn", "error", "off"].contains(&self.log_level.as_str()) {
            return Err(format!("log_level must be debug, info, warn, error or off, not '{}'.", self.log_level));
        }
        if self.control_port == 0 || (self.explorer_port != 0 && self.explorer_port == self.control_port) {
            return Err("control_port must be a port of its own (not 0, not the Explorer's).".into());
        }
        if self.models_folder.trim().is_empty() {
            return Err("models_folder is empty.".into());
        }
        if self.extra_args.iter().any(|a| ["--socket", "--models", "--ui", "--ui-token-file", "--ui-url-file", "--log-level", "--safe", "--only", "--skip"].contains(&a.as_str())) {
            return Err("extra_args repeats an option that has its own setting here; set that setting instead.".into());
        }
        Ok(())
    }

    pub fn save(&self) -> Result<(), String> {
        self.check()?;
        let path = config_path();
        if let Some(d) = path.parent() {
            std::fs::create_dir_all(d).map_err(|e| e.to_string())?;
        }
        let tmp = path.with_extension("json.tmp");
        std::fs::write(&tmp, serde_json::to_string_pretty(self).unwrap() + "\n").map_err(|e| e.to_string())?;
        std::fs::rename(&tmp, &path).map_err(|e| e.to_string())
    }

    pub fn folder(&self) -> PathBuf {
        expand(&self.models_folder)
    }

    /// The `niisa serve FOLDER ...` options these settings give.
    pub fn serve_args(&self) -> Vec<String> {
        let folder = self.folder();
        let mut a: Vec<String> = vec!["--models".into(), "--socket".into(), folder.join("niisa.sock").display().to_string(), "--log-level".into(), self.log_level.clone()];
        if self.explorer_port != 0 {
            a.extend(["--ui".into(), self.explorer_port.to_string(), "--ui-url-file".into(), niisa_dir().join("ui.url").display().to_string(),
                      "--ui-token-file".into(), expand(&self.token_file).display().to_string()]);
        }
        if self.safe {
            a.push("--safe".into());
        }
        for m in &self.only {
            a.extend(["--only".into(), m.clone()]);
        }
        for m in &self.skip {
            a.extend(["--skip".into(), m.clone()]);
        }
        a.extend(self.extra_args.iter().cloned());
        a
    }

    /// The token (the Explorer's), made once if there is none, readable by this user only.
    fn token(&self) -> Result<String, String> {
        let path = expand(&self.token_file);
        if let Ok(t) = std::fs::read_to_string(&path) {
            let t = t.lines().next().unwrap_or("").trim().to_string();
            if t.len() >= 16 {
                return Ok(t);
            }
        }
        let t = crate::ui::new_token();
        if let Some(d) = path.parent() {
            std::fs::create_dir_all(d).map_err(|e| e.to_string())?;
        }
        std::fs::write(&path, format!("{t}\n")).map_err(|e| format!("{}: {e}", path.display()))?;
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600));
        Ok(t)
    }
}

/// What the page's supervisor knows besides the server's own state.
struct State {
    /// The server should run (false after Stop, until Start).
    wanted: bool,
    /// An action in progress: (what, since).
    busy: Option<(String, Instant)>,
    /// Starts the supervisor made in the last ten minutes, and whether it gave up.
    restarts: VecDeque<Instant>,
    gave_up: bool,
    last_error: Option<String>,
    started: Instant,
    /// The models the server last listed, shown while it is too busy to ask.
    models: Option<Value>,
}

fn now() -> String {
    crate::log::now_iso()
}

/// A line in the page's own log (~/.local/niisa/control.log).
fn note(text: &str) {
    let path = niisa_dir().join("control.log");
    if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(&path) {
        let _ = writeln!(f, "{} {text}", now());
    }
}

/// A process's CPU % and memory in MB (crate::procs: /proc on Linux, ps elsewhere).
fn process_figures(pid: i64) -> Value {
    let (cpu, rss) = crate::procs::figures(pid as i32);
    json!({"cpu_percent": cpu, "memory_mb": rss.map(|r| (r / 1024.0).round())})
}

/// The Explorer's engine_info (what runs now, how many wait), which never waits for the server's
/// lock: None when the Explorer does not answer within two seconds.
fn engine_info(port: u16, token: &str) -> Option<Value> {
    if port == 0 {
        return None;
    }
    let mut s = TcpStream::connect_timeout(&([127, 0, 0, 1], port).into(), Duration::from_secs(2)).ok()?;
    s.set_read_timeout(Some(Duration::from_secs(2))).ok()?;
    let body = r#"{"tool":"engine_info","arguments":{}}"#;
    write!(s, "POST /call HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nX-Niisa-Token: {token}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).ok()?;
    let mut text = String::new();
    s.read_to_string(&mut text).ok()?;
    let json = text.split_once("\r\n\r\n")?.1;
    serde_json::from_str::<Value>(json).ok()?.get("result").cloned()
}

/// The last `n` lines of a file (it may be large: only its end is read).
fn tail(path: &Path, n: usize) -> Vec<String> {
    let Ok(mut f) = std::fs::File::open(path) else { return Vec::new() };
    let len = f.metadata().map(|m| m.len()).unwrap_or(0);
    let want = (n as u64 * 600).max(64 * 1024).min(len);
    use std::io::Seek;
    let _ = f.seek(std::io::SeekFrom::Start(len - want));
    let mut buf = Vec::new();
    let _ = f.read_to_end(&mut buf);
    let text = String::from_utf8_lossy(&buf);
    let mut lines: Vec<String> = text.lines().map(String::from).collect();
    if want < len && !lines.is_empty() {
        lines.remove(0); // cut in the middle
    }
    let skip = lines.len().saturating_sub(n);
    lines.split_off(skip)
}

/// The page's status: the server (control.rs status), its process, what it is doing, and the
/// supervisor's state.
fn status_of(cfg: &Config, state: &Mutex<State>, token: &str) -> Value {
    let folder = cfg.folder();
    // The Explorer's engine_info never waits for the server's lock. While a call holds the server
    // (a long save_rule, a commit), asking it for its models would wait (5 s, then "not answering",
    // and the Explorer link went away, Dec 1): the server is then busy, not down.
    let info = engine_info(cfg.explorer_port, token);
    let working = info.as_ref().is_some_and(|i| i.get("running").is_some_and(|r| !r.is_null()));
    let (mut v, running) = crate::control::status_with(&folder, !working);
    // Access control on or off (the user, Dec 29: say it, and offer to turn it on).
    let store = crate::access::load_for_change(&folder).ok();
    let admins: Vec<String> = store.iter().flat_map(|s| s.principals.iter().filter(|(_, (_, r))| r.iter().any(|x| x == crate::access::SERVER_ADMIN)).map(|(n, _)| n.clone())).collect();
    v["access"] = json!({"on": crate::access::store_path(&folder).exists(), "lost": !crate::access::store_path(&folder).exists() && !crate::access::is_off(&folder),
                         "server_admins": admins, "you": crate::sessions::os_user()});
    if running {
        // Dec 8: a start still loading its models, how far along (startup.rs)
        let doc: Option<Value> = std::fs::read(folder.join("logs").join(crate::startup::FILE)).ok().and_then(|b| serde_json::from_slice(&b).ok());
        if let Some(doc) = doc.filter(|d| d["pid"].is_number() && d["pid"].as_i64() == v["pid"].as_i64()) {
            let at = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64());
            if let Some(e) = crate::startup::estimate(&doc, at) {
                v["startup"] = e;
            }
        }
        if let Some(pid) = v["pid"].as_i64() {
            v["process"] = process_figures(pid);
        }
        if let Some(info) = &info {
            v["now"] = json!({"running": info.get("running"), "waiting": info.get("waiting"), "sessions": info["sessions"].get("total")});
            if v.get("models").is_none() {
                v["answering"] = json!(true);
                v["busy_server"] = json!(true);
            }
        }
        let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
        match v.get("models") {
            Some(m) => st.models = Some(m.clone()),
            None => {
                if let Some(m) = &st.models {
                    v["models"] = m.clone();
                }
            }
        }
    }
    let exe = std::env::current_exe().ok();
    let built = exe.as_ref().and_then(|p| std::fs::metadata(p).ok()).and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok()).map(|d| d.as_secs());
    let st = state.lock().unwrap_or_else(|p| p.into_inner());
    v["control"] = json!({
        "wanted": st.wanted,
        "busy": st.busy.as_ref().map(|(a, t)| json!({"action": a, "seconds": t.elapsed().as_secs()})),
        "auto_restart": cfg.auto_restart,
        "gave_up": st.gave_up,
        "restarts_last_10_min": st.restarts.len(),
        "last_error": st.last_error,
        "uptime_seconds": st.started.elapsed().as_secs(),
        "binary": exe.map(|p| p.display().to_string()),
        "binary_built": built,
        "config_file": config_path().display().to_string(),
        "explorer": if cfg.explorer_port != 0 { Some(format!("http://127.0.0.1:{}/?token={token}", cfg.explorer_port)) } else { None },
    });
    v
}

/// Run an action on its own thread, one at a time; the page polls the status for its end.
fn act(state: &Arc<Mutex<State>>, what: &str, f: impl FnOnce() -> Result<Value, String> + Send + 'static) -> Value {
    {
        let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
        if let Some((a, t)) = &st.busy {
            return json!({"ok": false, "error": format!("{a} is still running ({} s).", t.elapsed().as_secs())});
        }
        st.busy = Some((what.to_string(), Instant::now()));
        st.last_error = None;
    }
    note(&format!("{what}: asked"));
    let state = state.clone();
    let answer = json!({"ok": true, "started": what});
    let what = what.to_string();
    std::thread::spawn(move || {
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)).unwrap_or_else(|_| Err("it failed inside niisa".into()));
        let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
        st.busy = None;
        match r {
            Ok(v) => note(&format!("{what}: done {v}")),
            Err(e) => {
                note(&format!("{what}: failed: {e}"));
                st.last_error = Some(format!("{what}: {e}"));
            }
        }
    });
    answer
}

fn start_now(cfg: &Config) -> Result<Value, String> {
    let folder = cfg.folder();
    std::fs::create_dir_all(&folder).map_err(|e| format!("{}: {e}", folder.display()))?;
    crate::control::start_server(&folder, &cfg.serve_args(), Duration::from_secs(900))
}

/// Log lines for the page: the server's events (JSON, newest first, filtered), its start-up
/// output, the Desktop launcher's and this page's own.
fn logs(cfg: &Config, req: &Value) -> Value {
    let n = req["lines"].as_u64().unwrap_or(300).clamp(10, 3000) as usize;
    let text = req["text"].as_str().unwrap_or("").to_lowercase();
    let source = req["source"].as_str().unwrap_or("server");
    let path = match source {
        "startup" => cfg.folder().join("logs").join("server.out"),
        "launcher" => niisa_dir().join("desktop-launcher.log"),
        "control" => niisa_dir().join("control.log"),
        _ => cfg.folder().join("logs").join("niisa.log"),
    };
    if source != "server" {
        let lines: Vec<String> = tail(&path, n).into_iter().filter(|l| text.is_empty() || l.to_lowercase().contains(&text)).rev().collect();
        return json!({"source": source, "file": path.display().to_string(), "lines": lines});
    }
    let rank = |l: &str| match l { "error" => 3, "warn" => 2, "info" => 1, _ => 0 };
    let min = rank(req["level"].as_str().unwrap_or("info"));
    let skip_calls = req["calls"] == false;
    let mut events = Vec::new();
    for line in tail(&path, n * 8).into_iter().rev() {
        let Ok(e) = serde_json::from_str::<Value>(&line) else { continue };
        let level = e["level"].as_str().unwrap_or("info");
        if rank(level) < min || (skip_calls && matches!(e["kind"].as_str(), Some("call" | "client_connected" | "client_disconnected"))) {
            continue;
        }
        if !text.is_empty() && !line.to_lowercase().contains(&text) {
            continue;
        }
        events.push(e);
        if events.len() >= n {
            break;
        }
    }
    json!({"source": source, "file": path.display().to_string(), "events": events})
}

fn respond(out: &mut TcpStream, status: &str, kind: &str, body: &[u8]) {
    let head = format!("HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n", body.len());
    let _ = out.write_all(head.as_bytes()).and_then(|_| out.write_all(body)).and_then(|_| out.flush());
}

fn session(stream: TcpStream, state: Arc<Mutex<State>>, token: String) {
    let Ok(reader) = stream.try_clone() else { return };
    let mut out = stream;
    let mut reader = BufReader::new(reader);
    let mut line = String::new();
    if reader.read_line(&mut line).is_err() {
        return;
    }
    let mut parts = line.split_whitespace();
    let (method, target) = (parts.next().unwrap_or(""), parts.next().unwrap_or(""));
    let (mut length, mut given) = (0usize, String::new());
    loop {
        let mut h = String::new();
        if reader.read_line(&mut h).is_err() || h.trim().is_empty() {
            break;
        }
        if let Some((k, v)) = h.split_once(':') {
            match k.trim().to_ascii_lowercase().as_str() {
                "content-length" => length = v.trim().parse().unwrap_or(0),
                "x-niisa-token" => given = v.trim().to_string(),
                _ => {}
            }
        }
    }
    let path = target.split('?').next().unwrap_or("");
    match (method, path) {
        ("GET", "/") => respond(&mut out, "200 OK", "text/html; charset=utf-8", crate::theme::page(&crate::about::page(PAGE, "about")).as_bytes()),
        ("POST", "/api") => {
            if length > 1 << 20 {
                return respond(&mut out, "413 Payload Too Large", "application/json", br#"{"error": "The request is too large."}"#);
            }
            let mut body = vec![0u8; length];
            if reader.read_exact(&mut body).is_err() {
                return;
            }
            if given != token {
                return respond(&mut out, "403 Forbidden", "application/json", br#"{"error": "This page needs its token (the same as Niisa Explorer's). Paste it in the box on the page, or open the full link saved in ~/.local/niisa/control.url."}"#);
            }
            let req: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
            let answer = api(&req, &state, &token);
            respond(&mut out, "200 OK", "application/json", answer.to_string().as_bytes());
        }
        _ => respond(&mut out, "404 Not Found", "text/plain", b"Not found"),
    }
}

fn api(req: &Value, state: &Arc<Mutex<State>>, token: &str) -> Value {
    let cfg = match Config::load() {
        Ok(c) => c,
        Err(e) => return json!({"ok": false, "error": format!("The settings file cannot be read: {e}")}),
    };
    match req["action"].as_str().unwrap_or("") {
        "status" => json!({"ok": true, "status": status_of(&cfg, state, token), "theme": crate::theme::current(), "locale": crate::locale::json()}),
        // The default locale the Explorer shows numbers and dates in (locale.rs); "" follows the computer.
        "locale" => match crate::locale::set(req["locale"].as_str().unwrap_or("")) {
            Ok(l) => {
                note(&format!("locale: {}", if crate::locale::chosen().is_some() { l } else { "the computer's" }));
                json!({"ok": true, "locale": crate::locale::json()})
            }
            Err(e) => json!({"ok": false, "error": e}),
        },
        "theme" => match crate::theme::set(req["theme"].as_str().unwrap_or("")) {
            Ok(t) => {
                note(&format!("theme: {t}"));
                json!({"ok": true, "theme": t})
            }
            Err(e) => json!({"ok": false, "error": e}),
        },
        "logs" => json!({"ok": true, "logs": logs(&cfg, req)}),
        // Turn access control on (the user, Dec 29), as niisa access on: you as server admin.
        "access_on" => match crate::access::turn_on(&cfg.folder(), &crate::sessions::os_user()) {
            Ok(_) => {
                note(&format!("access control turned on: {} is server admin", crate::sessions::os_user()));
                json!({"ok": true})
            }
            Err(e) => json!({"ok": false, "error": e}),
        },
        "config" => json!({"ok": true, "config": cfg, "file": config_path().display().to_string(), "serve": cfg.serve_args(),
                           "defaults": Config::default()}),
        "save_config" => {
            let new: Config = match serde_json::from_value(req["config"].clone()) {
                Ok(c) => c,
                Err(e) => return json!({"ok": false, "error": format!("Those settings cannot be read: {e}")}),
            };
            match new.save() {
                Ok(()) => {
                    note(&format!("settings saved: {}", serde_json::to_string(&new).unwrap_or_default()));
                    json!({"ok": true, "note": if new.control_port != cfg.control_port {
                        "Saved. The new control port takes effect when this page starts again (log out and in, or niisa control install)." } else {
                        "Saved. Restart the server to apply them." }})
                }
                Err(e) => json!({"ok": false, "error": e}),
            }
        }
        "start" => {
            {
                let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
                st.wanted = true;
                st.gave_up = false;
                st.restarts.clear();
            }
            act(state, "start", move || start_now(&cfg))
        }
        "stop" | "force_stop" => {
            let force = req["action"] == "force_stop";
            state.lock().unwrap_or_else(|p| p.into_inner()).wanted = false;
            let folder = cfg.folder();
            act(state, if force { "force stop" } else { "stop" }, move || crate::control::stop_server(&folder, Duration::from_secs(if force { 10 } else { 60 }), force))
        }
        "restart" => {
            {
                let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
                st.wanted = true;
                st.gave_up = false;
                st.restarts.clear();
            }
            act(state, "restart", move || {
                let stopped = crate::control::stop_server(&cfg.folder(), Duration::from_secs(60), false)?;
                let mut v = start_now(&cfg)?;
                v["stopped"] = stopped;
                Ok(v)
            })
        }
        other => json!({"ok": false, "error": format!("Unknown action '{other}'.")}),
    }
}

/// Start the server again when it should run and does not (after a crash or a stop from
/// elsewhere), at most three times in ten minutes; then leave it to the page.
fn supervise(state: Arc<Mutex<State>>) {
    loop {
        std::thread::sleep(Duration::from_secs(3));
        let Ok(cfg) = Config::load() else { continue };
        let folder = cfg.folder();
        // not known (the processes cannot be listed) is not stopped: never start a second server
        let Ok((_, running)) = crate::control::try_status_with(&folder, true) else { continue };
        let start = {
            let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
            while st.restarts.front().is_some_and(|t| t.elapsed() > Duration::from_secs(600)) {
                st.restarts.pop_front();
            }
            if running || !st.wanted || st.busy.is_some() || !cfg.auto_restart || st.gave_up {
                false
            } else if st.restarts.len() >= 3 {
                st.gave_up = true;
                st.last_error = Some("The server stopped three times in ten minutes; it is left stopped. See the logs, then Start.".into());
                note("auto-restart: gave up after three starts in ten minutes");
                false
            } else {
                st.restarts.push_back(Instant::now());
                true
            }
        };
        if start {
            note("the server is not running: starting it");
            act(&state, "start (automatic)", move || start_now(&cfg));
        }
    }
}

/// `niisa control serve`: the page, and the supervisor; the server started if it is not running.
fn serve() -> ! {
    let cfg = Config::load().unwrap_or_else(|e| fail(&e));
    let token = cfg.token().unwrap_or_else(|e| fail(&e));
    let listener = TcpListener::bind(("127.0.0.1", cfg.control_port))
        .unwrap_or_else(|e| fail(&format!("port {} on 127.0.0.1: {e} (is niisa control already running?)", cfg.control_port)));
    let url = format!("http://127.0.0.1:{}/?token={token}", cfg.control_port);
    let _ = std::fs::write(niisa_dir().join("control.url"), format!("{url}\n"));
    eprintln!("niisa control: {url}");
    note(&format!("control page listening on 127.0.0.1:{}", cfg.control_port));
    let state = Arc::new(Mutex::new(State { wanted: true, busy: None, restarts: VecDeque::new(), gave_up: false, last_error: None, started: Instant::now(), models: None }));
    {
        let s = state.clone();
        std::thread::spawn(move || supervise(s));
    }
    for stream in listener.incoming() {
        let Ok(stream) = stream else { continue };
        let (state, token) = (state.clone(), token.clone());
        std::thread::spawn(move || session(stream, state, token));
    }
    std::process::exit(0)
}

fn fail(msg: &str) -> ! {
    eprintln!("error: {msg}");
    std::process::exit(1)
}

fn plist() -> PathBuf {
    home().join("Library/LaunchAgents").join(format!("{AGENT}.plist"))
}

/// `niisa control install`: start the page at login (a LaunchAgent), and now.
fn install() -> Value {
    let cfg = Config::load().unwrap_or_else(|e| fail(&e));
    if !config_path().exists() {
        cfg.save().unwrap_or_else(|e| fail(&e));
    }
    let exe = std::env::current_exe().unwrap_or_else(|e| fail(&e.to_string()));
    let log = niisa_dir().join("control.out");
    let esc = |s: &str| s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;");
    let body = format!(r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{AGENT}</string>
  <key>ProgramArguments</key>
  <array><string>{}</string><string>control</string><string>serve</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardErrorPath</key><string>{}</string>
  <key>StandardOutPath</key><string>{}</string>
</dict>
</plist>
"#, esc(&exe.display().to_string()), esc(&log.display().to_string()), esc(&log.display().to_string()));
    let path = plist();
    std::fs::create_dir_all(path.parent().unwrap()).unwrap_or_else(|e| fail(&e.to_string()));
    std::fs::write(&path, body).unwrap_or_else(|e| fail(&format!("{}: {e}", path.display())));
    let uid = unsafe { libc::getuid() };
    let domain = format!("gui/{uid}");
    let _ = std::process::Command::new("launchctl").args(["bootout", &format!("{domain}/{AGENT}")]).output();
    let r = std::process::Command::new("launchctl").args(["bootstrap", &domain, &path.display().to_string()]).output();
    let loaded = r.as_ref().is_ok_and(|o| o.status.success());
    let token = cfg.token().unwrap_or_default();
    json!({"installed": path.display().to_string(), "loaded": loaded,
           "error": r.ok().filter(|o| !o.status.success()).map(|o| String::from_utf8_lossy(&o.stderr).trim().to_string()),
           "page": format!("http://127.0.0.1:{}/?token={token}", cfg.control_port), "config": config_path().display().to_string(),
           "note": "The page starts at login and now, and starts the server if it is not running. niisa control uninstall takes it out."})
}

fn uninstall() -> Value {
    let uid = unsafe { libc::getuid() };
    let r = std::process::Command::new("launchctl").args(["bootout", &format!("gui/{uid}/{AGENT}")]).output();
    let removed = std::fs::remove_file(plist()).is_ok();
    json!({"unloaded": r.is_ok_and(|o| o.status.success()), "removed": removed,
           "note": "The page no longer starts at login; the niisa server keeps running until stopped."})
}

/// `niisa control [serve | start | install | uninstall | config]`.
pub fn main(args: &[String]) -> ! {
    let v = match args.get(2).map(String::as_str).unwrap_or("serve") {
        "serve" => serve(),
        "start" => {
            // The Desktop launcher: start the server with the settings, detached, unless it runs.
            let cfg = Config::load().unwrap_or_else(|e| fail(&e));
            match start_now(&cfg) {
                Ok(v) => v,
                Err(e) => fail(&e),
            }
        }
        "install" => install(),
        "uninstall" => uninstall(),
        "config" => {
            let cfg = Config::load().unwrap_or_else(|e| fail(&e));
            if !config_path().exists() {
                cfg.save().unwrap_or_else(|e| fail(&e));
            }
            json!({"file": config_path().display().to_string(), "config": cfg, "serve": cfg.serve_args()})
        }
        other => fail(&format!("unknown niisa control command '{other}': serve, start, install, uninstall or config")),
    };
    println!("{}", serde_json::to_string_pretty(&v).unwrap());
    std::process::exit(0)
}
