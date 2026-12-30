// SPDX-License-Identifier: AGPL-3.0-only
//! `niisa start | stop | restart | status DIR`: the server as a background service.
//!
//! DIR is a models folder (served with --models) or one model's engine directory. `start` runs
//! `niisa serve DIR --socket DIR/niisa.sock ...` in its own session, its stderr appended to
//! DIR/logs/server.out, and returns once the server answers on its socket (or says why it did
//! not start). DIR/niisa.pid records the process and the arguments it was started with, which
//! `restart` reuses. A server started some other way (the Claude Desktop launcher, a shell) is
//! found by its command line, so `stop`, `restart` and `status` work for it too.

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const PID_FILE: &str = "niisa.pid";
const SOCKET: &str = "niisa.sock";
/// Flags of these commands themselves, not passed on to serve.
const OWN_FLAGS: [&str; 1] = ["--wait"];
/// restart --normal: again as before, less --safe, --only and --skip.
const NORMAL: &str = "--normal";

fn fail(msg: &str) -> ! {
    eprintln!("error: {msg}");
    std::process::exit(1);
}

/// The process still runs: it exists and has not exited (a zombie, waiting for its parent to
/// collect it, has).
fn alive(pid: i32) -> bool {
    let exists = unsafe { libc::kill(pid, 0) == 0 || std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM) };
    exists && !crate::procs::zombie(pid)
}

fn canonical(p: &Path) -> PathBuf {
    std::fs::canonicalize(p).unwrap_or_else(|_| p.to_path_buf())
}

/// A running server for DIR: its process id, the arguments after `serve DIR`, and the folder it
/// runs in (relative paths in its arguments are from there).
struct Running {
    pid: i32,
    args: Vec<String>,
    cwd: Option<PathBuf>,
}

/// The folder a process runs in: /proc on Linux, lsof on macOS. None if it cannot be read.
fn cwd_of(pid: i32) -> Option<PathBuf> {
    if let Ok(p) = std::fs::read_link(format!("/proc/{pid}/cwd")) {
        return Some(p);
    }
    let out = std::process::Command::new("lsof").args(["-a", "-p", &pid.to_string(), "-d", "cwd", "-Fn"]).output().ok()?;
    String::from_utf8_lossy(&out.stdout).lines().find_map(|l| l.strip_prefix('n').map(PathBuf::from))
}

/// Servers whose command line is `niisa serve DIR ...`, whoever started them. An error when the
/// processes cannot be listed: that is not the same as none running (a start would start a second).
fn find(dir: &Path) -> Result<Vec<Running>, String> {
    let want = canonical(dir);
    // a server is `niisa serve`, or this program under another name (a renamed or side-by-side build)
    let me = std::env::current_exe().ok().and_then(|p| p.file_name().map(|n| n.to_string_lossy().to_string()));
    let ours = |w: &str| w.ends_with("niisa") || me.as_deref().is_some_and(|m| Path::new(w).file_name().is_some_and(|n| n.to_string_lossy() == m));
    let mut found = Vec::new();
    for (pid, words) in crate::procs::list()? {
        let words: Vec<&str> = words.iter().map(String::as_str).collect();
        let Some(at) = words.iter().position(|w| *w == "serve") else { continue };
        if at == 0 || !ours(words[at - 1]) || pid == std::process::id() as i32 {
            continue;
        }
        let Some(d) = words.get(at + 1).map(Path::new) else { continue };
        // A relative DIR is from the server's own folder, not this one: two servers each started
        // as `serve models` in different folders are different servers (Dec 5). If its folder
        // cannot be read, a relative DIR does not match: stop must never reach another server.
        let cwd = cwd_of(pid);
        let full = if d.is_absolute() { Some(d.to_path_buf()) } else { cwd.as_ref().map(|c| c.join(d)) };
        if full.is_some_and(|f| canonical(&f) == want) {
            found.push(Running { pid, args: words[at + 2..].iter().map(|s| s.to_string()).collect(), cwd });
        }
    }
    Ok(found)
}

fn flag<'a>(args: &'a [String], name: &str) -> Option<&'a str> {
    args.windows(2).find(|w| w[0] == name).map(|w| w[1].as_str())
}

/// `niisa report [MODEL] --summary TEXT [--call FILE] [--include-elements] [--include-values]
/// [--models FOLDER]` (0.2 item 10): report_issue on the running server, as the person running it
/// (so with the log's latest warnings). Prints the issue; it is saved in FOLDER/reports/ too.
pub fn report(args: &[String]) -> Result<String, String> {
    let folder = match flag(args, "--models") {
        Some(f) => PathBuf::from(f),
        None => crate::setup::default_folder()?,
    };
    let summary = flag(args, "--summary").ok_or("usage: niisa report [MODEL] --summary TEXT [--call FILE.json] [--include-elements] [--include-values] [--models FOLDER]")?;
    let mut a = json!({"summary": summary});
    let mut i = 2;
    while i < args.len() {
        if matches!(args[i].as_str(), "--models" | "--summary" | "--call") {
            i += 2;
            continue;
        }
        if !args[i].starts_with("--") && a.get("model").is_none() {
            a["model"] = json!(args[i]);
        }
        i += 1;
    }
    if let Some(f) = flag(args, "--call") {
        let text = std::fs::read_to_string(f).map_err(|e| format!("{f}: {e}"))?;
        a["call"] = serde_json::from_str(&text).map_err(|e| format!("{f} is not JSON: {e}"))?;
    } else {
        a["last_error"] = json!(false);
    }
    for (f, k) in [("--include-elements", "include_elements"), ("--include-values", "include_values")] {
        if args.iter().any(|x| x == f) {
            a[k] = json!(true);
        }
    }
    let socket = folder.join("niisa.sock");
    let v = ask(&socket, "report_issue", a, Duration::from_secs(60))
        .ok_or_else(|| format!("No niisa server answers on {}: start it (niisa start), then run niisa report again.", socket.display()))?;
    if let Some(p) = v["problem"].as_str() {
        return Err(format!("{p} {}", v["suggestion"].as_str().unwrap_or("")).trim().to_string());
    }
    let mut out = format!("# {}

{}", v["title"].as_str().unwrap_or(""), v["body"].as_str().unwrap_or(""));
    if let Some(f) = v["file"].as_str() {
        out.push_str(&format!("
(Saved to {f}. Nothing was sent.)
"));
    }
    Ok(out)
}

/// One request to the server on its socket, with a deadline: the answer's JSON, or None.
fn ask(socket: &Path, tool: &str, arguments: Value, wait: Duration) -> Option<Value> {
    let mut s = UnixStream::connect(socket).ok()?;
    s.set_read_timeout(Some(wait)).ok()?;
    let lines = [json!({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26",
                       "clientInfo": {"name": "niisa status", "version": env!("CARGO_PKG_VERSION")}}}),
                 json!({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})];
    for l in lines {
        writeln!(s, "{l}").ok()?;
    }
    for line in BufReader::new(s).lines() {
        let v: Value = serde_json::from_str(&line.ok()?).ok()?;
        if v["id"] == 1 {
            return serde_json::from_str(v["result"]["content"][0]["text"].as_str()?).ok();
        }
    }
    None
}

fn socket_of(dir: &Path, args: &[String]) -> PathBuf {
    flag(args, "--socket").map(PathBuf::from).unwrap_or_else(|| dir.join(SOCKET))
}

/// The socket of a running server; a relative --socket is from the server's folder. Kept
/// relative when that is this folder too, as a socket's whole path must be short.
fn socket_of_running(dir: &Path, r: &Running) -> PathBuf {
    let s = socket_of(dir, &r.args);
    let here = std::env::current_dir().ok().map(|h| canonical(&h));
    match (&r.cwd, flag(&r.args, "--socket")) {
        (Some(c), Some(_)) if s.is_relative() && here != Some(canonical(c)) => c.join(s),
        _ => s,
    }
}

/// `niisa status DIR`: whether a server runs, since when, on which build, and what it serves,
/// asking the server for its models only when `ask_models` (a question that waits
/// for the server: Niisa Control skips it while a call holds the server, Dec 1).
pub fn status_with(dir: &Path, ask_models: bool) -> (Value, bool) {
    try_status_with(dir, ask_models).unwrap_or_else(|e| (json!({"running": null, "error": e, "dir": dir.display().to_string()}), false))
}

/// `status`, or an error when whether a server runs cannot be known (the processes cannot be
/// listed). Starts and Niisa Control's watch use this: they must not take "unknown" for "stopped".
pub fn try_status_with(dir: &Path, ask_models: bool) -> Result<(Value, bool), String> {
    let running = find(dir)?;
    let Some(r) = running.first() else {
        return Ok((json!({"running": false, "dir": dir.display().to_string()}), false));
    };
    let socket = socket_of_running(dir, r);
    let up = crate::procs::elapsed(r.pid);
    let exe = std::env::current_exe().ok();
    let built_ago = exe.as_ref().and_then(|p| std::fs::metadata(p).ok()).and_then(|m| m.modified().ok()).and_then(|t| t.elapsed().ok()).map(|d| d.as_secs());
    let mut v = json!({"running": true, "pid": r.pid, "dir": dir.display().to_string(), "socket": socket.display().to_string(),
                       "uptime_seconds": up, "arguments": r.args,
                       "newer_build_installed": matches!((up, built_ago), (Some(u), Some(b)) if b < u)});
    if running.len() > 1 {
        v["other_pids"] = json!(running[1..].iter().map(|x| x.pid).collect::<Vec<_>>());
    }
    if !ask_models {
        return Ok((v, true));
    }
    match ask(&socket, "describe_model", json!({}), Duration::from_secs(5)) {
        Some(d) => {
            v["models"] = d.get("models").cloned().unwrap_or_else(|| json!([d.get("model")]));
            for k in ["unavailable", "server_mode"] {
                if let Some(x) = d.get(k) {
                    v[k] = x.clone();
                }
            }
        }
        None => v["answering"] = json!(false),
    }
    Ok((v, true))
}

/// `niisa stop DIR`: SIGTERM, then wait for the process to finish its call and exit.
fn stop(dir: &Path, wait: Duration) -> Value {
    stop_server(dir, wait, false).unwrap_or_else(|e| fail(&e))
}

/// Stop the server for DIR: SIGTERM and wait for it to finish its call, or with `force`
/// SIGKILL at once (open sandboxes are lost; committed work is safe).
pub fn stop_server(dir: &Path, wait: Duration, force: bool) -> Result<Value, String> {
    let running = find(dir)?;
    if running.is_empty() {
        let _ = std::fs::remove_file(dir.join(PID_FILE));
        return Ok(json!({"stopped": false, "running": false}));
    }
    let t = Instant::now();
    for r in &running {
        unsafe { libc::kill(r.pid, if force { libc::SIGKILL } else { libc::SIGTERM }) };
    }
    while running.iter().any(|r| alive(r.pid)) && t.elapsed() < wait {
        std::thread::sleep(Duration::from_millis(100));
    }
    let left: Vec<i32> = running.iter().filter(|r| alive(r.pid)).map(|r| r.pid).collect();
    if !left.is_empty() {
        return Err(format!("the server (pid {left:?}) has not stopped after {} s; a call may still be running. Wait, or stop it at once with kill -KILL {} \
(committed work is safe; open sandboxes are lost)", wait.as_secs(), left[0]));
    }
    let _ = std::fs::remove_file(dir.join(PID_FILE));
    Ok(json!({"stopped": true, "forced": force, "pids": running.iter().map(|r| r.pid).collect::<Vec<_>>(), "seconds": (t.elapsed().as_secs_f64() * 10.0).round() / 10.0}))
}

/// `niisa start DIR [serve options]`: start in the background, return once it answers.
fn start(dir: &Path, given: &[String], wait: Duration) -> Value {
    start_server(dir, given, wait).unwrap_or_else(|e| fail(&e))
}

/// Start the server for DIR in its own session (so whoever started it can go away), and wait
/// until it answers: what it serves, or why it did not start.
pub fn start_server(dir: &Path, given: &[String], wait: Duration) -> Result<Value, String> {
    let folder = !dir.join("api.json").exists();
    if folder && !dir.is_dir() {
        return Err(format!("{} is neither a models folder nor a model's engine directory", dir.display()));
    }
    // One start at a time for DIR (Dec 9): two at once both spawned a server, and in a models
    // folder, which has no lock of its own, the second took the socket while serving nothing. A
    // second start waits here, then finds the first one's server running.
    let logs = dir.join("logs");
    std::fs::create_dir_all(&logs).map_err(|e| format!("{}: {e}", logs.display()))?;
    let lock_path = logs.join("start.lock");
    let lock = std::fs::OpenOptions::new().create(true).truncate(false).write(true).open(&lock_path)
        .map_err(|e| format!("{}: {e}", lock_path.display()))?;
    use std::os::fd::AsRawFd;
    if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX) } != 0 {
        return Err(format!("{}: {}", lock_path.display(), std::io::Error::last_os_error()));
    }
    if let (v, true) = try_status_with(dir, true)? {
        let mut v = v;
        v["started"] = json!(false);
        v["note"] = json!("A server for this folder is already running; niisa restart starts it again.");
        return Ok(v);
    }
    let mut args: Vec<String> = given.to_vec();
    if folder && !args.iter().any(|a| a == "--models") {
        args.insert(0, "--models".into());
    }
    if flag(&args, "--socket").is_none() {
        args.extend(["--socket".to_string(), dir.join(SOCKET).display().to_string()]);
    }
    let socket = socket_of(dir, &args);
    // A Unix socket's path is short (104 bytes on macOS, 108 on Linux): say so before starting.
    if socket.as_os_str().len() >= 104 {
        return Err(format!("the socket path {} is {} characters, too long for a Unix socket (at most 103). Pass a shorter one with --socket PATH.",
                      socket.display(), socket.as_os_str().len()));
    }
    let out_path = logs.join("server.out");
    let mut out = std::fs::OpenOptions::new().create(true).append(true).open(&out_path).map_err(|e| format!("{}: {e}", out_path.display()))?;
    let from = out.seek(SeekFrom::End(0)).unwrap_or(0);
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let t = Instant::now();
    let mut cmd = std::process::Command::new(&exe);
    cmd.arg("serve").arg(dir).args(&args).stdin(std::process::Stdio::null()).stdout(std::process::Stdio::null())
        .stderr(out.try_clone().map_err(|e| e.to_string())?);
    unsafe {
        cmd.pre_exec(|| {
            libc::setsid(); // its own session: closing this terminal does not stop it
            Ok(())
        });
    }
    let mut child = cmd.spawn().map_err(|e| format!("could not start {}: {e}", exe.display()))?;
    let pid = child.id() as i32;
    let record = json!({"pid": pid, "arguments": args, "binary": exe.display().to_string(), "started": crate::log::now_iso()});
    let _ = std::fs::write(dir.join(PID_FILE), format!("{record}\n"));
    // What the server has printed since this start.
    let printed = || -> String {
        let read = || -> Option<String> {
            let mut f = std::fs::File::open(&out_path).ok()?;
            f.seek(SeekFrom::Start(from)).ok()?;
            let mut s = String::new();
            f.read_to_string(&mut s).ok()?;
            Some(s)
        };
        read().unwrap_or_default()
    };
    let mut ready: Option<Value> = None;
    loop {
        if let Ok(Some(code)) = child.try_wait() {
            let _ = std::fs::remove_file(dir.join(PID_FILE));
            let text = printed();
            let tail: Vec<&str> = text.lines().rev().take(15).collect::<Vec<_>>().into_iter().rev().collect();
            return Err(format!("the server stopped while starting ({code}). Its last words ({}):\n{}", out_path.display(), tail.join("\n")));
        }
        if ready.is_none() {
            ready = printed().lines().find_map(|l| serde_json::from_str::<Value>(l).ok().and_then(|v| v.get("ready").cloned()));
        }
        if ready.is_some() && UnixStream::connect(&socket).is_ok() {
            break;
        }
        if t.elapsed() > wait {
            return Err(format!("the server (pid {pid}) has not answered after {} s; it may still be opening large models. \
niisa status {} tells when it does; its output is in {}", wait.as_secs(), dir.display(), out_path.display()));
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    let ready = ready.unwrap_or(Value::Null);
    let mut v = json!({"started": true, "pid": pid, "dir": dir.display().to_string(), "socket": socket.display().to_string(),
                       "seconds": (t.elapsed().as_secs_f64() * 10.0).round() / 10.0, "models": ready["models"], "safe": ready["safe"],
                       "output": out_path.display().to_string()});
    if ready["unavailable"].as_array().is_some_and(|u| !u.is_empty()) {
        v["unavailable"] = ready["unavailable"].clone();
    }
    if let Some(url) = printed().lines().find_map(|l| l.strip_prefix("niisa UI: ")) {
        v["explorer"] = json!(url);
    }
    Ok(v)
}

/// The arguments a server was started with: its pid file's, else its command line's.
pub fn previous_args(dir: &Path) -> Option<Vec<String>> {
    let from_file = std::fs::read_to_string(dir.join(PID_FILE)).ok().and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| v["pid"].as_i64().is_some_and(|p| alive(p as i32)))
        .and_then(|v| v["arguments"].as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect::<Vec<_>>()));
    from_file.or_else(|| find(dir).ok()?.into_iter().next().map(|r| r.args))
}

/// `niisa start|stop|restart|status DIR [...]`.
pub fn main(args: &[String]) -> ! {
    let command = args[1].as_str();
    let Some(dir) = args.get(2).filter(|a| !a.starts_with("--")).map(PathBuf::from) else {
        fail(&format!("usage: niisa {command} DIR{}", if command == "start" || command == "restart" { " [serve options]" } else { "" }));
    };
    let rest: Vec<String> = args[3..].to_vec();
    let wait = Duration::from_secs_f64(flag(&rest, "--wait").and_then(|w| w.parse().ok()).unwrap_or(if command == "stop" { 30.0 } else { 600.0 }));
    let serve_args: Vec<String> = {
        let mut out = Vec::new();
        let mut it = rest.iter();
        while let Some(a) = it.next() {
            if OWN_FLAGS.contains(&a.as_str()) {
                it.next();
            } else if a != NORMAL {
                out.push(a.clone());
            }
        }
        out
    };
    let (v, ok) = match command {
        "status" => try_status_with(&dir, true).unwrap_or_else(|e| fail(&e)),
        "stop" => (stop(&dir, wait), true),
        "start" => (start(&dir, &serve_args, wait), true),
        _ => {
            // restart: the arguments given, else those it was started with
            let normal = rest.iter().any(|a| a == NORMAL);
            let again = if serve_args.is_empty() { previous_args(&dir).unwrap_or_default() } else { serve_args };
            let again = crate::ui::without_safe(again, normal);
            let stopped = stop(&dir, Duration::from_secs(30));
            let mut v = start(&dir, &again, wait);
            v["stopped"] = stopped;
            (v, true)
        }
    };
    println!("{}", serde_json::to_string_pretty(&v).unwrap());
    std::process::exit(if ok { 0 } else { 3 })
}
