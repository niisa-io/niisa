// SPDX-License-Identifier: AGPL-3.0-only
//! The Explorer's server page (stage plan, order after 8b.1): who is connected and how the
//! process is doing. Each agent session (a socket client, or the stdio one) is recorded with the
//! client it named at initialize, its calls and the sandboxes it created; a sampler keeps the last
//! hour of memory, CPU and calls in memory, every 10 seconds. Nothing here is saved.

use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::ops::{Deref, DerefMut};
use std::sync::atomic::{AtomicU64, Ordering};
use std::cell::Cell;
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// The key in initialize's `_meta` naming the session's principal (`niisa connect --principal`).
pub const PRINCIPAL_META: &str = "niisa/principal";
/// A call slower than this counts as slow.
const SLOW: Duration = Duration::from_secs(1);
const SAMPLE_EVERY: Duration = Duration::from_secs(10);
const SAMPLES: usize = 360; // one hour
/// The Engine view's figures are over the calls of the last five minutes, up to this many.
const WINDOW: Duration = Duration::from_secs(300);
const WINDOW_CALLS: usize = 50_000;
const SLOW_KEPT: usize = 20;
/// A session that called within this time is active; one silent longer than SILENT may be dead.
const ACTIVE: u64 = 30;
const SILENT: u64 = 600;
const SESSIONS_SHOWN: usize = 50;

struct Session {
    id: u64,
    kind: &'static str,
    client: Option<String>,
    version: Option<String>, // the client's own
    /// Who the session acts for (milestone 10 step 1, docs/identity-and-access.md): the
    /// operating-system user of the process at the other end, or the name it gave.
    principal: String,
    /// Milestone 10 step 3: the token it gave at initialize (its id), or why that was refused.
    token: Option<Result<String, String>>,
    connected: u64,
    last_call: Option<u64>,
    calls: u64,
    last_tool: Option<String>,
    last_model: Option<String>,
    sandboxes: Vec<(Option<String>, String)>, // (model, sandbox id) it created
}

static SESSIONS: Mutex<Vec<Session>> = Mutex::new(Vec::new());
static NEXT: AtomicU64 = AtomicU64::new(1);
/// Agents connected at once: the most so far, the most since the last sample, and when one last
/// left (0: none has). Changed only under SESSIONS' lock.
static MOST: AtomicU64 = AtomicU64::new(0);
static MOST_SAMPLE: AtomicU64 = AtomicU64::new(0);
static LAST_LEFT: AtomicU64 = AtomicU64::new(0);
static AGENT_CALLS: AtomicU64 = AtomicU64::new(0);
static UI_CALLS: AtomicU64 = AtomicU64::new(0);
static SLOW_CALLS: AtomicU64 = AtomicU64::new(0);
static SERIES: Mutex<VecDeque<Value>> = Mutex::new(VecDeque::new());

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// The server's principal (milestone 10 step 1): `--principal NAME` on `niisa serve`, or the
/// operating-system user that started it. The stdio session and the Explorer act for it.
static SERVER_PRINCIPAL: std::sync::OnceLock<String> = std::sync::OnceLock::new();

/// Set the server's principal once, at start.
pub fn set_server_principal(name: String) {
    let _ = SERVER_PRINCIPAL.set(name);
}

pub fn server_principal() -> String {
    SERVER_PRINCIPAL.get().cloned().unwrap_or_else(os_user)
}

/// A principal's name as given: 1 to 64 letters, digits, '.', '_', '-' or '@'. The problem, or None.
pub fn principal_problem(name: &str) -> Option<String> {
    let ok = !name.is_empty() && name.len() <= 64 && name.chars().all(|c| c.is_ascii_alphanumeric() || ".-_@".contains(c));
    (!ok).then(|| format!("Principal '{name}' is not a name niisa takes: use 1 to 64 letters, digits, '.', '_', '-' or '@'."))
}

fn user_name(uid: libc::uid_t) -> Option<String> {
    let mut buf = vec![0 as libc::c_char; 4096];
    let mut pw: libc::passwd = unsafe { std::mem::zeroed() };
    let mut out: *mut libc::passwd = std::ptr::null_mut();
    let rc = unsafe { libc::getpwuid_r(uid, &mut pw, buf.as_mut_ptr(), buf.len(), &mut out) };
    if rc != 0 || out.is_null() || pw.pw_name.is_null() {
        return None;
    }
    unsafe { std::ffi::CStr::from_ptr(pw.pw_name) }.to_str().ok().map(String::from)
}

/// The operating-system user this process runs as (its name, or uid-N).
pub fn os_user() -> String {
    let uid = unsafe { libc::getuid() };
    user_name(uid).unwrap_or_else(|| format!("uid-{uid}"))
}

/// The operating-system user of the process at the other end of a Unix socket.
pub fn peer_user(stream: &std::os::unix::net::UnixStream) -> Option<String> {
    use std::os::fd::AsRawFd;
    let fd = stream.as_raw_fd();
    #[cfg(target_os = "linux")]
    let uid = {
        let mut cred: libc::ucred = unsafe { std::mem::zeroed() };
        let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
        let rc = unsafe { libc::getsockopt(fd, libc::SOL_SOCKET, libc::SO_PEERCRED, &mut cred as *mut _ as *mut libc::c_void, &mut len) };
        if rc != 0 {
            return None;
        }
        cred.uid
    };
    #[cfg(not(target_os = "linux"))]
    let uid = {
        let (mut uid, mut gid): (libc::uid_t, libc::gid_t) = (0, 0);
        if unsafe { libc::getpeereid(fd, &mut uid, &mut gid) } != 0 {
            return None;
        }
        uid
    };
    Some(user_name(uid).unwrap_or_else(|| format!("uid-{uid}")))
}

/// A session starts, acting for the server's principal: its id.
pub fn open(kind: &'static str) -> u64 {
    open_as(kind, server_principal())
}

/// A session starts, acting for `principal`: its id.
pub fn open_as(kind: &'static str, principal: String) -> u64 {
    let id = NEXT.fetch_add(1, Ordering::Relaxed);
    let mut s = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    s.push(Session { id, kind, client: None, version: None, principal, token: None, connected: now(), last_call: None, calls: 0, last_tool: None, last_model: None, sandboxes: Vec::new() });
    MOST.fetch_max(s.len() as u64, Ordering::Relaxed);
    MOST_SAMPLE.fetch_max(s.len() as u64, Ordering::Relaxed);
    id
}

/// A session that authenticated with a token before it began (HTTP, step 4): it acts for the
/// token's principal, and its calls are checked against the token.
pub fn open_with_token(kind: &'static str, principal: String, token: String) -> u64 {
    let id = open_as(kind, principal);
    let mut s = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    if let Some(x) = s.iter_mut().find(|x| x.id == id) {
        x.token = Some(Ok(token));
    }
    id
}

pub fn close(id: u64) {
    let mut s = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    s.retain(|s| s.id != id);
    LAST_LEFT.store(now(), Ordering::Relaxed);
}

/// Who makes the call now, for a commit's Activity record (docs/activity-design.md): the
/// connection (its session, kind, and the name and version its client gave), or the Explorer
/// for a call without a session; and the call's tool. The call this thread runs, so it is the
/// call making the commit.
pub fn caller() -> (Value, Option<String>) {
    let id = CURRENT.with(|c| c.get());
    let running = id.and_then(|id| RUNNING.lock().unwrap_or_else(|p| p.into_inner()).as_ref()
        .and_then(|all| all.get(&id).map(|r| (r.session, r.tool.clone()))));
    let Some((session, tool)) = running else { return (json!({"kind": "not recorded"}), None) };
    let Some(id) = session else { return (json!({"kind": "explorer", "principal": server_principal()}), Some(tool)) };
    let all = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    let s = all.iter().find(|s| s.id == id);
    let mut by = json!({"session": id, "kind": s.map_or("gone", |s| s.kind), "client": s.and_then(|s| s.client.clone()),
                        "client_version": s.and_then(|s| s.version.clone()), "principal": s.map(|s| s.principal.clone())});
    match s.and_then(|s| s.token.clone()) {
        Some(Ok(t)) => by["token"] = json!(t),
        Some(Err(problem)) => by["token_problem"] = json!(problem),
        None => {}
    }
    (by, Some(tool))
}

/// The session that created a sandbox, if it is still connected.
pub fn creator(model: &str, sandbox: &str) -> Option<Value> {
    let all = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    all.iter().find(|s| s.sandboxes.iter().any(|(m, sb)| sb == sandbox && m.as_deref().is_none_or(|m| m == model)))
        .map(|s| json!({"session": s.id, "kind": s.kind, "client": s.client, "client_version": s.version, "principal": s.principal}))
}

/// A call starts or ends outside `hold` (the stdio server, which owns its hub): what the Engine
/// view and caller() see.
pub fn begin(session: Option<u64>, tool: &str, model: Option<&str>) {
    start_running(0, session, tool, model, Instant::now());
}

pub fn end() {
    stop_running(0);
}

/// A finished call, for the Engine view.
struct Call {
    at: Instant,
    tool: String,
    wait: Duration,
    work: Duration,
}

/// A call holding the hub's lock now (several, when reads share it).
struct Running {
    session: Option<u64>,
    tool: String,
    model: Option<String>,
    since: Instant,
}

static CALLS: Mutex<VecDeque<Call>> = Mutex::new(VecDeque::new());
static SLOWEST: Mutex<VecDeque<Value>> = Mutex::new(VecDeque::new());
/// Running calls by ticket (0: the stdio server's call), oldest first.
static RUNNING: Mutex<Option<BTreeMap<u64, Running>>> = Mutex::new(None);
thread_local! {
    /// The ticket of the call this thread runs.
    static CURRENT: Cell<Option<u64>> = const { Cell::new(None) };
}
static WAITING: Mutex<Option<HashMap<u64, Instant>>> = Mutex::new(None);
static TICKET: AtomicU64 = AtomicU64::new(1);
static WAIT_MAX_US: AtomicU64 = AtomicU64::new(0); // since the last sample

/// Takes itself off the waiting list however the wait ends.
struct Ticket(u64);

impl Drop for Ticket {
    fn drop(&mut self) {
        if let Some(w) = WAITING.lock().unwrap_or_else(|p| p.into_inner()).as_mut() {
            w.remove(&self.0);
        }
    }
}

/// The hub, held by a call: alone (a write) or beside other reads; what holds it and what waits
/// for it are in the Engine view. The small locks here are never held while waiting for the hub's,
/// so the view always answers.
pub struct Held<G> {
    /// None once upgraded (`upgrade`): the call goes on under the upgraded guard.
    guard: Option<G>,
    wait: Duration,
    got: Instant,
    ticket: u64,
    /// The calls running when this one asked for the lock (at most 3, oldest first): what it
    /// waited behind, logged if the call turns out slow (`slow_hold`).
    behind: Vec<(Option<u64>, String, Option<String>)>,
    session: Option<u64>,
    tool: String,
    model: Option<String>,
}

/// What the hub lock guards: whoever takes it alone first takes in the sandboxes opened beside
/// other calls (docs/create-sandbox-alongside.md), so code holding it alone sees them as any other.
pub trait Absorb {
    fn absorb_fresh(&mut self);
}

impl Absorb for crate::hub::Hub {
    fn absorb_fresh(&mut self) {
        crate::hub::Hub::absorb_fresh(self)
    }
}

/// Take the lock alone, the sandboxes opened beside other calls taken in.
pub fn write_absorbed<T: Absorb>(lock: &parking_lot::RwLock<T>) -> parking_lot::RwLockWriteGuard<'_, T> {
    let mut g = lock.write();
    g.absorb_fresh();
    g
}

/// Wait for the lock alone, for a session (None: the Explorer or the stdio client) calling a tool.
pub fn hold<'a, T: Absorb>(lock: &'a parking_lot::RwLock<T>, session: Option<u64>, tool: &str, model: Option<&str>) -> Held<parking_lot::RwLockWriteGuard<'a, T>> {
    held(|| write_absorbed(lock), session, tool, model)
}

/// Wait for the lock shared with other reads (docs/concurrency.md, step A).
pub fn hold_read<'a, T>(lock: &'a parking_lot::RwLock<T>, session: Option<u64>, tool: &str, model: Option<&str>) -> Held<parking_lot::RwLockReadGuard<'a, T>> {
    held(|| lock.read(), session, tool, model)
}

/// Wait for the lock as a writer that first prepares beside readers (docs/concurrency.md, step
/// B): other writers wait, reads go on, until `upgrade` takes it alone.
pub fn hold_upgradable<'a, T>(lock: &'a parking_lot::RwLock<T>, session: Option<u64>, tool: &str, model: Option<&str>) -> Held<parking_lot::RwLockUpgradableReadGuard<'a, T>> {
    held(|| lock.upgradable_read(), session, tool, model)
}

impl<'a, T: Absorb> Held<parking_lot::RwLockUpgradableReadGuard<'a, T>> {
    /// Take the lock alone, once the readers in it now are done; the same call goes on.
    pub fn upgrade(mut self) -> Held<parking_lot::RwLockWriteGuard<'a, T>> {
        let mut guard = parking_lot::RwLockUpgradableReadGuard::upgrade(self.guard.take().expect("not upgraded yet"));
        guard.absorb_fresh();
        Held { guard: Some(guard), wait: self.wait, got: self.got, ticket: self.ticket, behind: std::mem::take(&mut self.behind), session: self.session, tool: std::mem::take(&mut self.tool), model: self.model.take() }
    }
}

impl<'a, T> Held<parking_lot::RwLockWriteGuard<'a, T>> {
    /// Let readers back in, still holding out other writers; the same call goes on.
    pub fn downgrade(mut self) -> Held<parking_lot::RwLockUpgradableReadGuard<'a, T>> {
        let guard = parking_lot::RwLockWriteGuard::downgrade_to_upgradable(self.guard.take().expect("not downgraded yet"));
        Held { guard: Some(guard), wait: self.wait, got: self.got, ticket: self.ticket, behind: std::mem::take(&mut self.behind), session: self.session, tool: std::mem::take(&mut self.tool), model: self.model.take() }
    }
}

/// Wait until every call waiting for the hub now has taken it (or `limit` passes), so a batch's
/// next call goes after them, as it would if its calls were sent one by one (socket.rs
/// answer_batch). Calls that start waiting later are not waited for.
pub fn let_waiting_in(limit: Duration) {
    let waiting = |ids: &[u64]| WAITING.lock().unwrap_or_else(|p| p.into_inner()).as_ref().is_some_and(|w| ids.iter().any(|i| w.contains_key(i)));
    let now: Vec<u64> = WAITING.lock().unwrap_or_else(|p| p.into_inner()).as_ref().map(|w| w.keys().copied().collect()).unwrap_or_default();
    let start = Instant::now();
    while !now.is_empty() && waiting(&now) && start.elapsed() < limit {
        std::thread::sleep(Duration::from_micros(200));
    }
}

fn held<G>(take: impl FnOnce() -> G, session: Option<u64>, tool: &str, model: Option<&str>) -> Held<G> {
    let asked = Instant::now();
    let behind: Vec<_> = RUNNING.lock().unwrap_or_else(|p| p.into_inner()).as_ref()
        .map(|r| r.values().take(3).map(|c| (c.session, c.tool.clone(), c.model.clone())).collect()).unwrap_or_default();
    let ticket = Ticket(TICKET.fetch_add(1, Ordering::Relaxed));
    WAITING.lock().unwrap_or_else(|p| p.into_inner()).get_or_insert_with(HashMap::new).insert(ticket.0, asked);
    let guard = take();
    let id = ticket.0;
    drop(ticket);
    let got = Instant::now();
    let wait = got.duration_since(asked);
    WAIT_MAX_US.fetch_max(wait.as_micros() as u64, Ordering::Relaxed);
    start_running(id, session, tool, model, got);
    Held { guard: Some(guard), wait, got, ticket: id, behind, session, tool: tool.chars().take(40).collect(), model: model.map(String::from) }
}

/// Who made a call: the agent's client name, "agent" if it gave none, "explorer" for the
/// Explorer (every call without a session takes the hub from ui.rs).
fn who(session: Option<u64>) -> String {
    let Some(id) = session else { return "explorer".into() };
    SESSIONS.lock().unwrap_or_else(|p| p.into_inner()).iter().find(|s| s.id == id)
        .and_then(|s| s.client.clone()).unwrap_or_else(|| "agent".into())
}

/// A call starts running on this thread: the Engine view lists it, and caller() finds it.
fn start_running(id: u64, session: Option<u64>, tool: &str, model: Option<&str>, since: Instant) {
    RUNNING.lock().unwrap_or_else(|p| p.into_inner()).get_or_insert_with(BTreeMap::new)
        .insert(id, Running { session, tool: tool.to_string(), model: model.map(String::from), since });
    CURRENT.with(|c| c.set(Some(id)));
}

fn stop_running(id: u64) {
    if let Some(r) = RUNNING.lock().unwrap_or_else(|p| p.into_inner()).as_mut() {
        r.remove(&id);
    }
    CURRENT.with(|c| if c.get() == Some(id) { c.set(None) });
}

impl<G> Held<G> {
    /// Time waiting for the lock, and time since it was got.
    pub fn times(&self) -> (Duration, Duration) {
        (self.wait, self.got.elapsed())
    }
}

impl<G: Deref> Deref for Held<G> {
    type Target = G::Target;
    fn deref(&self) -> &G::Target {
        self.guard.as_ref().expect("held")
    }
}

impl<G: DerefMut> DerefMut for Held<G> {
    fn deref_mut(&mut self) -> &mut G::Target {
        self.guard.as_mut().expect("held")
    }
}

impl<G> Drop for Held<G> {
    fn drop(&mut self) {
        // Before the guard goes (fields drop after this), so it is this call's entry that is
        // cleared; an upgraded hold leaves it to the hold it became.
        if self.guard.is_some() {
            stop_running(self.ticket);
            let work = self.got.elapsed();
            drop(self.guard.take()); // the hub is let go before the log is written
            // A call this slow, as the person or agent saw it: how long it waited for the hub and
            // behind what, and how long it worked (docs/roadmap.md, the Explorer freezing).
            if self.wait + work >= SLOW {
                let behind: Vec<Value> = self.behind.iter().map(|(s, t, m)| json!({"who": who(*s), "session": s, "tool": t, "model": m})).collect();
                crate::log::event(crate::log::Level::Warn, "slow_hold", json!({"who": who(self.session), "session": self.session, "tool": self.tool, "model": self.model,
                                                                              "wait_ms": ms(self.wait), "work_ms": ms(work), "waited_behind": behind}));
            }
        }
    }
}

fn ms(d: Duration) -> f64 {
    (d.as_secs_f64() * 1e6).round() / 1e3
}

/// How long ago the earliest of some calls began, from how long ago each ended and how long it
/// worked. Calls are kept in the order they were recorded, which may not be the order they began.
fn window(calls: impl Iterator<Item = (Duration, Duration)>) -> Duration {
    calls.map(|(ago, work)| ago + work).max().unwrap_or_default()
}

/// Half, the slowest 1% and the slowest of some times, in milliseconds.
fn spread(mut v: Vec<Duration>) -> Value {
    v.sort_unstable();
    let at = |p: f64| v.get((((v.len() as f64) * p).ceil() as usize).saturating_sub(1)).map(|d| ms(*d));
    json!({"p50": at(0.5), "p99": at(0.99), "max": v.last().map(|d| ms(*d))})
}

/// The Engine view (docs/swarm-design.md): what runs, what waits, how long calls took in the last
/// five minutes, and who is connected. Takes no model's lock.
pub fn engine() -> Value {
    // Each session's oldest running call (the Agents table's "Now"), taken before the sessions'
    // lock: the small locks are never held together.
    let mut now_by_session: HashMap<u64, (String, Option<String>, Duration)> = HashMap::new();
    let (running, running_calls) = {
        let all = RUNNING.lock().unwrap_or_else(|p| p.into_inner());
        let oldest = all.as_ref().and_then(|m| m.values().min_by_key(|r| r.since)).map(|r| (r.session, r.tool.clone(), r.model.clone(), r.since.elapsed()));
        for r in all.iter().flat_map(|m| m.values()) {
            if let Some(sid) = r.session {
                let took = r.since.elapsed();
                if now_by_session.get(&sid).is_none_or(|n| n.2 < took) {
                    now_by_session.insert(sid, (r.tool.clone(), r.model.clone(), took));
                }
            }
        }
        (oldest, all.as_ref().map_or(0, |m| m.len()))
    };
    let (waiting, longest) = {
        let w = WAITING.lock().unwrap_or_else(|p| p.into_inner());
        let all = w.as_ref();
        (all.map_or(0, |m| m.len()), all.and_then(|m| m.values().min().map(|t| t.elapsed())))
    };
    let mut by_tool: BTreeMap<String, (Vec<Duration>, Vec<Duration>)> = BTreeMap::new();
    let (mut waits, mut works) = (Vec::new(), Vec::new());
    let span;
    {
        let mut calls = CALLS.lock().unwrap_or_else(|p| p.into_inner());
        while calls.front().is_some_and(|c| c.at.elapsed() > WINDOW) {
            calls.pop_front();
        }
        span = window(calls.iter().map(|c| (c.at.elapsed(), c.work)));
        for c in calls.iter() {
            waits.push(c.wait);
            works.push(c.work);
            let t = by_tool.entry(c.tool.clone()).or_default();
            t.0.push(c.wait);
            t.1.push(c.work);
        }
    }
    let n = works.len();
    // Work per second of time: over 100% when reads run side by side (one call thread each).
    let busy: f64 = works.iter().map(|d| d.as_secs_f64()).sum();
    let secs = span.as_secs_f64().max(1.0);
    let mut tools: Vec<Value> = by_tool.into_iter()
        .map(|(tool, (wait, work))| json!({"tool": tool, "calls": work.len(), "total_s": (work.iter().map(|d| d.as_secs_f64()).sum::<f64>() * 1e3).round() / 1e3, "wait_ms": spread(wait), "work_ms": spread(work)}))
        .collect();
    tools.sort_by(|a, b| b["total_s"].as_f64().partial_cmp(&a["total_s"].as_f64()).unwrap());
    tools.truncate(50); // names come from clients: the view stays short whatever they call
    let t = now();
    let all = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    let quiet = |s: &Session| t.saturating_sub(s.last_call.unwrap_or(s.connected));
    let name = |id: u64| all.iter().find(|s| s.id == id).map(|s| s.client.clone().unwrap_or_else(|| format!("{} #{id}", s.kind)));
    let mut last: Vec<&Session> = all.iter().collect();
    last.sort_by_key(|s| (quiet(s), s.id));
    json!({
        "running": running.map(|(sid, tool, model, took)| json!({"session": sid, "client": sid.and_then(name), "tool": tool, "model": model, "ms": ms(took)})),
        "running_calls": running_calls,
        "waiting": waiting, "longest_wait_ms": longest.map(ms),
        "window_s": span.as_secs(), "calls": n, "calls_per_s": ((n as f64 / secs) * 10.0).round() / 10.0, "busy_percent": (busy / secs * 1000.0).round() / 10.0,
        "wait_ms": spread(waits), "work_ms": spread(works), "tools": tools,
        "sessions": {"total": all.len(), "most": MOST.load(Ordering::Relaxed), "since_start": NEXT.load(Ordering::Relaxed) - 1,
                     "last_left_s": Some(LAST_LEFT.load(Ordering::Relaxed)).filter(|x| *x > 0).map(|x| t.saturating_sub(x)),
                     "active": all.iter().filter(|s| quiet(s) <= ACTIVE).count(), "silent": all.iter().filter(|s| quiet(s) > SILENT).count(),
                     "shown": last.iter().take(SESSIONS_SHOWN).map(|s| {
                         let now = now_by_session.get(&s.id);
                         json!({"id": s.id, "kind": s.kind, "client": s.client, "version": s.version, "principal": s.principal, "calls": s.calls, "quiet_s": quiet(s), "last_tool": s.last_tool, "last_model": s.last_model,
                                "now_tool": now.map(|n| n.0.clone()), "now_model": now.and_then(|n| n.1.clone()), "now_ms": now.map(|n| ms(n.2))})
                     }).collect::<Vec<_>>()},
        "slow": SLOWEST.lock().unwrap_or_else(|p| p.into_inner()).iter().rev().cloned().collect::<Vec<_>>(),
        "series": series(),
    })
}

/// A message a session sent and the answer it got, and how long it took.
pub fn record(id: u64, message: &Value, answer: Option<&Value>, took: Duration) {
    record_split(id, message, answer, Duration::ZERO, took);
}

/// As `record`, with the time waiting for the hub's lock apart from the time working.
pub fn record_split(id: u64, message: &Value, answer: Option<&Value>, wait: Duration, work: Duration) {
    let took = wait + work;
    let method = message["method"].as_str().unwrap_or_default();
    let mut all = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    let Some(s) = all.iter_mut().find(|s| s.id == id) else { return };
    if method == "initialize" {
        let c = &message["params"]["clientInfo"];
        s.client = c["name"].as_str().map(String::from);
        s.version = c["version"].as_str().map(String::from);
        // `niisa connect --principal NAME` puts the name here (a local connection is trusted:
        // it can read the models folder anyway, docs/identity-and-access.md). A name niisa does
        // not take was refused by connect; one sent otherwise is ignored.
        // An HTTP session's principal is its bearer token's alone (http.rs): what it sends here
        // could otherwise sign its commits with another name.
        let meta = if s.kind == "http" { &Value::Null } else { &message["params"]["_meta"] };
        if let Some(p) = meta[PRINCIPAL_META].as_str().filter(|p| principal_problem(p).is_none()) {
            s.principal = p.to_string();
        }
        // A token (`niisa connect --token`) names the principal, and narrows it (access.rs).
        if let Some(secret) = meta[crate::access::TOKEN_META].as_str() {
            match crate::access::token_at_initialize(secret) {
                Ok((id, principal)) => {
                    s.principal = principal;
                    s.token = Some(Ok(id));
                }
                Err(problem) => s.token = Some(Err(problem)),
            }
        }
    }
    if method != "tools/call" {
        return;
    }
    AGENT_CALLS.fetch_add(1, Ordering::Relaxed);
    if took >= SLOW {
        SLOW_CALLS.fetch_add(1, Ordering::Relaxed);
    }
    let tool = message["params"]["name"].as_str().unwrap_or_default().to_string();
    let model = message["params"]["arguments"]["model"].as_str().map(String::from);
    {
        let mut calls = CALLS.lock().unwrap_or_else(|p| p.into_inner());
        while calls.len() >= WINDOW_CALLS || calls.front().is_some_and(|c| c.at.elapsed() > WINDOW) {
            calls.pop_front();
        }
        calls.push_back(Call { at: Instant::now(), tool: tool.chars().take(40).collect(), wait, work });
    }
    if took >= SLOW {
        let mut slow = SLOWEST.lock().unwrap_or_else(|p| p.into_inner());
        slow.push_back(json!({"t": now(), "session": id, "client": s.client, "tool": tool.chars().take(40).collect::<String>(), "model": model, "wait_ms": ms(wait), "work_ms": ms(work)}));
        while slow.len() > SLOW_KEPT {
            slow.pop_front();
        }
    }
    s.calls += 1;
    s.last_call = Some(now());
    if model.is_some() {
        s.last_model = model.clone();
    }
    if tool == "create_sandbox" {
        let text = answer.and_then(|a| a["result"]["content"][0]["text"].as_str()).and_then(|t| serde_json::from_str::<Value>(t).ok());
        if let Some(sid) = text.as_ref().and_then(|t| t["sandbox"].as_str()) {
            s.sandboxes.push((model, sid.to_string()));
        }
    }
    s.last_tool = Some(tool);
}

/// An Explorer call, and how long it took.
pub fn ui_call(took: Duration) {
    UI_CALLS.fetch_add(1, Ordering::Relaxed);
    if took >= SLOW {
        SLOW_CALLS.fetch_add(1, Ordering::Relaxed);
    }
}

/// The sessions now, each with the sandboxes it created that are still open (`open` lists
/// (model, sandbox id) pairs).
pub fn list(open: &[(String, String)]) -> Value {
    let all = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
    Value::Array(all.iter().map(|s| {
        let mine: Vec<Value> = s.sandboxes.iter().filter(|(m, sid)| open.iter().any(|(om, os)| os == sid && m.as_ref().map_or(true, |m| m == om)))
            .map(|(m, sid)| json!({"model": m, "sandbox": sid})).collect();
        json!({"id": s.id, "kind": s.kind, "client": s.client, "version": s.version, "principal": s.principal, "connected": s.connected, "last_call": s.last_call, "calls": s.calls,
               "last_tool": s.last_tool, "last_model": s.last_model, "sandboxes": mine})
    }).collect())
}

/// The last hour, one sample per 10 seconds: time, memory (MB, as the OS counts it), CPU (%),
/// agent and Explorer calls and slow calls in that interval.
pub fn series() -> Value {
    Value::Array(SERIES.lock().unwrap_or_else(|p| p.into_inner()).iter().cloned().collect())
}

/// Start the sampler (once).
pub fn start_sampler() {
    static STARTED: std::sync::Once = std::sync::Once::new();
    STARTED.call_once(|| {
        std::thread::spawn(|| {
            let (mut cpu, mut at) = (crate::memory::cpu_seconds(), Instant::now());
            let (mut a, mut u, mut sl) = (0u64, 0u64, 0u64);
            loop {
                std::thread::sleep(SAMPLE_EVERY);
                let (c, t) = (crate::memory::cpu_seconds(), Instant::now());
                let pct = ((c - cpu) / t.duration_since(at).as_secs_f64().max(0.001) * 100.0 * 10.0).round() / 10.0;
                (cpu, at) = (c, t);
                let (na, nu, ns) = (AGENT_CALLS.load(Ordering::Relaxed), UI_CALLS.load(Ordering::Relaxed), SLOW_CALLS.load(Ordering::Relaxed));
                let agents = {
                    let all = SESSIONS.lock().unwrap_or_else(|p| p.into_inner());
                    MOST_SAMPLE.swap(all.len() as u64, Ordering::Relaxed)
                };
                let sample = json!({"t": now(), "memory_mb": crate::memory::mb(crate::memory::footprint_bytes()), "cpu": pct,
                                    "agents": agents, "agent_calls": na - a, "ui_calls": nu - u, "slow_calls": ns - sl,
                                    "wait_max_ms": WAIT_MAX_US.swap(0, Ordering::Relaxed) as f64 / 1e3});
                (a, u, sl) = (na, nu, ns);
                let mut s = SERIES.lock().unwrap_or_else(|p| p.into_inner());
                s.push_back(sample);
                while s.len() > SAMPLES {
                    s.pop_front();
                }
            }
        });
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_window_starts_with_the_call_that_began_first() {
        let ms = Duration::from_millis;
        // a short call that waited for a long one, recorded before it
        assert_eq!(window([(ms(10), ms(1)), (ms(9), ms(1500))].into_iter()), ms(1509));
        assert_eq!(window([(ms(9), ms(1500)), (ms(10), ms(1))].into_iter()), ms(1509));
        assert_eq!(window(std::iter::empty()), Duration::ZERO);
    }
}
