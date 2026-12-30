// SPDX-License-Identifier: AGPL-3.0-only
//! One durable server shared by several MCP clients (`niisa serve DIR --socket PATH`).
//!
//! Only one process may hold an engine directory, but a client such as Claude Desktop starts a
//! server process per session. With `--socket`, the process holding the directory answers every
//! connection on a Unix socket on a fixed pool of call threads: reads side by side, writes one at a time, and
//! each session runs `niisa connect PATH`, which passes its stdio through. Sessions come and go;
//! the server stays.

use crate::log;
use crate::hub::Hub;
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use parking_lot::RwLock;
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

/// One message in, its answer out (None for notifications), for a session: the call is in the
/// Engine view while it waits and runs, and is recorded with its time waiting for the lock apart
/// from its time working.
pub(crate) fn answer_for(hub: &RwLock<Hub>, line: &str, sid: Option<u64>) -> Option<Value> {
    answer_with(hub, line, sid, None)
}

/// A reply sent before the call is done (`answer_with`).
pub(crate) type Early<'e> = Option<&'e mut dyn FnMut(Option<Value>)>;

/// NIISA_CHECKPOINT_BEFORE_ANSWER=1: a checkpoint a call made due is written before its answer
/// is sent, as before Dec 8, for comparison.
pub(crate) fn checkpoint_before_answer() -> bool {
    std::env::var("NIISA_CHECKPOINT_BEFORE_ANSWER").is_ok_and(|v| v == "1")
}

/// As `answer_for`; with `early`, a call that changes a model sends its answer through it once
/// its link fills are done, and then makes any checkpoint it made due (Dec 8: an agent's commit
/// waited 6.7 to 16.4 s for one at full size). The answer is then returned as None. Writers stay
/// held out and a stop waits until the checkpoint is done, as before.
pub(crate) fn answer_with(hub: &RwLock<Hub>, line: &str, sid: Option<u64>, early: Early) -> Option<Value> {
    let r = answer_inner(hub, line, sid, early);
    // A refused call, kept as the session's last error for report_issue (0.2 item 10).
    if let (Some(sid), Some(out)) = (sid, r.as_ref()) {
        if out["result"]["isError"] == true {
            if let Ok(m) = serde_json::from_str::<Value>(line) {
                if m["method"] == "tools/call" {
                    crate::report::remember(sid, m["params"]["name"].as_str().unwrap_or(""), &m["params"]["arguments"], &out["result"]);
                }
            }
        }
    }
    r
}

fn answer_inner(hub: &RwLock<Hub>, line: &str, sid: Option<u64>, early: Early) -> Option<Value> {
    let message = match serde_json::from_str::<Value>(line) {
        Ok(m) => m,
        Err(e) => return Some(json!({"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": format!("Parse error: {e}")}})),
    };
    let p = &message["params"];
    let (tool, model) = (p["name"].as_str().or(message["method"].as_str()).unwrap_or(""), p["arguments"]["model"].as_str());
    if message["method"] == "tools/call" {
        crate::opening::wait(hub, tool, model, Duration::from_secs(3));
    }
    if message["method"] == "tools/call" && tool == "batch" {
        if let Some(r) = answer_batch(hub, &message, sid) {
            return Some(r);
        }
    }
    // A read that changes nothing shares the hub with other reads (docs/concurrency.md, step A);
    // anything else, or a read that turns out to need it alone, takes it alone.
    {
        let held = crate::sessions::hold_read(hub, sid, tool, model);
        if held.can_share(&message) {
            // Held until the answer is written, so a stop signal waits for this call (log.rs).
            let busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
            let mut r = held.handle_read(&message);
            let (wait, work) = held.times();
            let broken = held.any_broken();
            drop(held);
            if broken {
                // A sandbox write panicked partway (crash-only, Step E): reopen with the hub alone.
                crate::sessions::hold(hub, sid, tool, model).reopen_into(&mut r);
            }
            drop(busy);
            if let Some(sid) = sid {
                crate::sessions::record_split(sid, &message, r.as_ref(), wait, work);
            }
            return r;
        }
    }
    // A write prepares what it can beside readers, then takes the hub alone to publish
    // (docs/concurrency.md, step B). Other writers wait throughout, so nothing moves in between.
    // A sandbox structure call first runs alone up to its rebuild (milliseconds, changing
    // nothing), then makes the rebuild beside readers, then publishes (docs/sandbox-rebuilds.md).
    // The work budget (engine.rs `budget`) covers the plan, the rebuild and the call, not the link fills after.
    // Dec 29: counted from before it waits for the hub, so a running checkpoint gives way to it
    let _writing = crate::checkpointer::writing();
    let budget = if message["method"] == "tools/call" { crate::engine::budget::start(tool) } else { None };
    let (prep, busy) = if message["method"] == "tools/call" && crate::server::PLANNED_REBUILDS.contains(&tool) && !crate::server::no_plan() {
        let mut alone = crate::sessions::hold(hub, sid, tool, model);
        let busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        let planned = alone.plan_rebuild(&message);
        let prep = alone.downgrade();
        if planned {
            prep.build_planned(&message);
        }
        (prep, busy)
    } else {
        let prep = crate::sessions::hold_upgradable(hub, sid, tool, model);
        let busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        (prep, busy)
    };
    prep.prepare(&message);
    let t = Instant::now();
    let mut held = prep.upgrade();
    let crash_only = crate::hub::ExitOnPanic; // dropped before `held`: a panic exits holding it
    let r = held.handle_call(&message);
    drop(budget);
    // Link fills read their sources beside readers too, and take the hub alone only to write
    // each link's cells.
    let mut split = Split(Some(held.downgrade()));
    let early = early.filter(|_| !checkpoint_before_answer());
    if early.is_none() {
        crate::hub::links_after(&mut split, &message, t);
    } else {
        crate::hub::fills_after(&mut split, &message, t);
    }
    let (wait, work) = split.0.as_ref().expect("held").times();
    if let Some(sid) = sid {
        crate::sessions::record_split(sid, &message, r.as_ref(), wait, work);
    }
    let r = match early {
        Some(send) => {
            send(r);
            crate::hub::checkpoints_after(&mut split, &message);
            None
        }
        None => r,
    };
    let held = split.0.take().expect("held");
    drop(crash_only);
    drop(busy);
    drop(held);
    r
}

/// A batch, one call at a time (the user, Nov 29: the Explorer showed "Reading…" until an agent's
/// whole batch was done): each call takes the hub only for itself, as if sent on its own, so
/// readers and other agents get in between; the answer is the one a whole batch gives
/// (server.rs run_batch). None: run it whole (safe mode, or no single model to work on).
fn answer_batch(hub: &RwLock<Hub>, message: &Value, sid: Option<u64>) -> Option<Value> {
    let args = message["params"]["arguments"].as_object().cloned().unwrap_or_default();
    {
        // Rights (milestone 10 step 2), under the call's session so they are its caller's.
        let held = crate::sessions::hold_read(hub, sid, "batch", args.get("model").and_then(Value::as_str));
        if let Some(refusal) = held.batch_refusal(&args) {
            return Some(json!({"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": refusal.to_string()}], "isError": true}}));
        }
    }
    let (i, own, tools) = hub.read().batch_target(args.get("model"))?;
    let start = Instant::now();
    let ts = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0);
    let mut inner = args.clone();
    inner.shift_remove("model");
    let (answer, is_error, error) = crate::server::run_batch(&inner, &tools, &own, |t, mut a| {
        a.insert("model".into(), json!(own));
        let msg = json!({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": t, "arguments": a}});
        let r = answer_for(hub, &msg.to_string(), sid).unwrap_or(Value::Null);
        // Let the calls waiting for the hub now take it before this batch's next call: a write
        // letting readers back in wakes them, but this thread could take the hub alone again
        // before a woken reader ran, and under load a reader then waited for the whole batch
        // (on the test server, Nov 30).
        crate::sessions::let_waiting_in(Duration::from_millis(200));
        let result = &r["result"];
        let text = result["content"][0]["text"].as_str().unwrap_or("null");
        let body: Value = serde_json::from_str(text).unwrap_or(Value::Null);
        let refused = result["isError"] != false;
        let why = refused.then(|| (body["error"].as_str().unwrap_or("ApiError").to_string(), body["problem"].as_str().unwrap_or_default().to_string()));
        (body, refused, why)
    });
    let h = hub.read();
    if h.batch_target(args.get("model")).map(|t| t.0) != Some(i) {
        return Some(json!({"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": answer.to_string()}], "isError": is_error}}));
    }
    Some(json!({"jsonrpc": "2.0", "id": message["id"], "result": h.finish_batch(i, &args, start, ts, answer, is_error, error)}))
}

/// A call for the pool: the line, its session, and where its answer (as text) goes.
pub(crate) struct Job {
    pub(crate) line: String,
    pub(crate) sid: u64,
    pub(crate) reply: mpsc::SyncSender<Option<String>>,
}

/// How many threads run calls (NIISA_CALL_THREADS; default: the machine's cores, at least 2).
pub(crate) fn call_threads() -> usize {
    std::env::var("NIISA_CALL_THREADS").ok().and_then(|v| v.parse::<usize>().ok()).filter(|&n| n > 0)
        .unwrap_or_else(|| std::thread::available_parallelism().map(|n| n.get()).unwrap_or(2).max(2))
}

/// A fixed set of threads that run every session's calls. A session's own thread only reads
/// its socket and writes the answers, so what a call allocates stays on these few threads: an
/// allocator that keeps memory per thread (mimalloc) then holds it per call thread, not per
/// connected agent (200 agents: about 900 MB against 206 MB, Nov 28). A call that panics drops
/// its answer, which closes its session as before; the thread goes on with the next call.
pub(crate) fn call_pool(hub: Arc<RwLock<Hub>>, threads: usize) -> mpsc::Sender<Job> {
    let (tx, rx) = mpsc::channel::<Job>();
    let rx = Arc::new(Mutex::new(rx));
    for n in 0..threads {
        let (hub, rx) = (hub.clone(), rx.clone());
        let spawned = std::thread::Builder::new().name(format!("niisa-call-{n}")).spawn(move || loop {
            let job = rx.lock().unwrap_or_else(|p| p.into_inner()).recv();
            let Ok(job) = job else { return };
            let Job { line, sid, reply } = job;
            // The answer goes back as soon as it is ready (answer_with); a panic sends none.
            let mut sent = false;
            let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                let mut send = |v: Option<Value>| {
                    sent = true;
                    let _ = reply.send(v.map(|v| v.to_string()));
                };
                answer_with(&hub, &line, Some(sid), Some(&mut send)).map(|v| v.to_string())
            }));
            if let Ok(r) = r {
                if !sent {
                    let _ = reply.send(r);
                }
            }
        });
        if let Err(e) = spawned {
            log::event(log::Level::Error, "call_thread_not_started", json!({"problem": e.to_string()}));
        }
    }
    log::event(log::Level::Debug, "call_pool", json!({"threads": threads}));
    tx
}

fn session(calls: mpsc::Sender<Job>, stream: UnixStream, id: u64) {
    log::event(log::Level::Debug, "client_connected", json!({"client": id}));
    let Ok(reader) = stream.try_clone() else { return };
    let mut out = stream;
    // The user at the other end acts unless the session names another at initialize.
    let sid = crate::sessions::open_as("socket", crate::sessions::peer_user(&out).unwrap_or_else(crate::sessions::server_principal));
    let (reply, answers) = mpsc::sync_channel::<Option<String>>(1);
    for line in BufReader::new(reader).lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        // One call at a time per session, in the order sent, as before.
        if calls.send(Job { line, sid, reply: reply.clone() }).is_err() {
            break;
        }
        let Ok(r) = answers.recv() else { break }; // the call panicked
        if let Some(r) = r {
            if writeln!(out, "{r}").and_then(|_| out.flush()).is_err() {
                break;
            }
        }
    }
    crate::sessions::close(sid);
    log::event(log::Level::Debug, "client_disconnected", json!({"client": id}));
}

/// Answer connections on `path` until the process is stopped (SIGTERM stops it cleanly).
pub fn serve(hub: Hub, path: &Path) -> ! {
    let shared = Arc::new(RwLock::new(hub));
    crate::checkpointer::start(shared.clone());
    serve_shared(shared, path)
}

/// As `serve`, for a hub the modeller UI shares (`--ui`).
pub fn serve_shared(slot: Arc<RwLock<Hub>>, path: &Path) -> ! {
    // Its own session, so the client that started it can close without taking it along.
    unsafe { libc::setsid() };
    // This process holds the directory's lock, so a socket file left there is stale.
    let _ = std::fs::remove_file(path);
    let listener = UnixListener::bind(path).unwrap_or_else(|e| {
        log::event(log::Level::Error, "fatal", json!({"problem": format!("socket {}: {e}", path.display()), "exit_code": 1}));
        eprintln!("error: socket {}: {e}", path.display());
        std::process::exit(1)
    });
    let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    log::event(log::Level::Info, "listening", json!({"socket": path.display().to_string()}));
    crate::sessions::start_sampler();
    let calls = call_pool(slot, call_threads());
    let next = AtomicU64::new(1);
    for stream in listener.incoming() {
        let Ok(stream) = stream else { continue };
        let calls = calls.clone();
        let id = next.fetch_add(1, Ordering::Relaxed);
        std::thread::spawn(move || session(calls, stream, id));
    }
    std::process::exit(0)
}

/// `niisa connect PATH [--wait SECONDS] [--probe]`: pass stdio through to a server's socket,
/// waiting up to SECONDS (default 0) for it to accept. --probe only checks that it accepts.
/// When the server goes away while the client is still talking (a restart), the session
/// reconnects for up to a minute: it sends the client's initialize handshake again (its answer
/// is dropped) and then the requests that had no answer yet.
/// `principal` (from `--principal`) goes into initialize's `_meta`, so the server records the
/// session as acting for it.
pub fn connect(path: &Path, wait: f64, probe: bool, principal: Option<&str>, token: Option<&str>) -> i32 {
    use std::sync::atomic::{AtomicBool, Ordering};
    let open = |deadline: Instant| -> Option<UnixStream> {
        loop {
            match UnixStream::connect(path) {
                Ok(s) => return Some(s),
                Err(_) if Instant::now() >= deadline => return None,
                Err(_) => std::thread::sleep(Duration::from_millis(100)),
            }
        }
    };
    let Some(stream) = open(Instant::now() + Duration::from_secs_f64(wait)) else {
        if !probe {
            eprintln!("error: no niisa server on {}", path.display());
        }
        return 1;
    };
    if probe {
        return 0;
    }
    // What a reconnect needs: the handshake lines, and requests sent without an answer yet.
    struct State {
        up: Option<UnixStream>,
        handshake: Vec<String>,
        pending: Vec<(String, String)>, // (id as JSON, line)
    }
    let Ok(up) = stream.try_clone() else { return 1 };
    let principal: Option<String> = principal.map(String::from);
    let token: Option<String> = token.map(String::from);
    let state = Arc::new(Mutex::new(State { up: Some(up), handshake: Vec::new(), pending: Vec::new() }));
    let closed = Arc::new(AtomicBool::new(false));
    {
        let (state, closed) = (state.clone(), closed.clone());
        std::thread::spawn(move || {
            for line in std::io::stdin().lock().lines() {
                let Ok(line) = line else { break };
                let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
                let mut line = line;
                if principal.is_some() || token.is_some() {
                    if let Ok(mut m) = serde_json::from_str::<Value>(&line) {
                        if m["method"] == "initialize" && m["params"].is_object() {
                            if !m["params"]["_meta"].is_object() {
                                m["params"]["_meta"] = json!({});
                            }
                            if let Some(p) = &principal {
                                m["params"]["_meta"][crate::sessions::PRINCIPAL_META] = json!(p);
                            }
                            if let Some(t) = &token {
                                m["params"]["_meta"][crate::access::TOKEN_META] = json!(t);
                            }
                            line = m.to_string();
                        }
                    }
                }
                if let Ok(m) = serde_json::from_str::<Value>(&line) {
                    if m["method"] == "initialize" || m["method"] == "notifications/initialized" {
                        st.handshake.push(line.clone());
                    } else if m.get("id").is_some() && m.get("method").is_some() {
                        st.pending.push((m["id"].to_string(), line.clone()));
                    }
                }
                if let Some(up) = st.up.as_mut() {
                    if writeln!(up, "{line}").and_then(|_| up.flush()).is_err() {
                        st.up = None; // resent from pending once reconnected
                    }
                }
            }
            closed.store(true, Ordering::SeqCst);
            let st = state.lock().unwrap_or_else(|p| p.into_inner());
            if let Some(up) = st.up.as_ref() {
                let _ = up.shutdown(std::net::Shutdown::Write);
            }
        });
    }
    let stdout = std::io::stdout();
    let mut down = stream;
    loop {
        for line in BufReader::new(&down).lines() {
            let Ok(line) = line else { break };
            if let Ok(m) = serde_json::from_str::<Value>(&line) {
                if m["id"] == json!("niisa-reconnect") {
                    continue; // the answer to a replayed initialize
                }
                if m.get("id").is_some() && m.get("method").is_none() {
                    let id = m["id"].to_string();
                    state.lock().unwrap_or_else(|p| p.into_inner()).pending.retain(|(x, _)| *x != id);
                }
            }
            let mut out = stdout.lock();
            if writeln!(out, "{line}").and_then(|_| out.flush()).is_err() {
                return 0;
            }
        }
        if closed.load(Ordering::SeqCst) {
            return 0;
        }
        // The server went away while the client is still there: reconnect and replay.
        state.lock().unwrap_or_else(|p| p.into_inner()).up = None;
        let Some(fresh) = open(Instant::now() + Duration::from_secs(60)) else {
            eprintln!("error: the niisa server on {} went away and did not come back", path.display());
            return 1;
        };
        let Ok(mut up) = fresh.try_clone() else { return 1 };
        let mut st = state.lock().unwrap_or_else(|p| p.into_inner());
        let mut lines: Vec<String> = st.handshake.iter().map(|l| match serde_json::from_str::<Value>(l) {
            Ok(mut m) if m["method"] == "initialize" => {
                m["id"] = json!("niisa-reconnect");
                m.to_string()
            }
            _ => l.clone(),
        }).collect();
        lines.extend(st.pending.iter().map(|(_, l)| l.clone()));
        if lines.iter().try_for_each(|l| writeln!(up, "{l}")).and_then(|_| up.flush()).is_err() {
            continue;
        }
        st.up = Some(up);
        drop(st);
        down = fresh;
    }
}

/// A writer's hold that lets readers in except while it writes (step B, link fills).
pub(crate) struct Split<'a>(pub(crate) Option<crate::sessions::Held<parking_lot::RwLockUpgradableReadGuard<'a, Hub>>>);

impl crate::hub::LinkLock for Split<'_> {
    fn hub(&self) -> &Hub {
        self.0.as_ref().expect("held")
    }
    fn alone<R>(&mut self, f: impl FnOnce(&mut Hub) -> R) -> R {
        let mut w = self.0.take().expect("held").upgrade();
        let r = f(&mut w);
        self.0 = Some(w.downgrade());
        r
    }
}
