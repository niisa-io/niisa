// SPDX-License-Identifier: AGPL-3.0-only
//! Models opened beside the ones already served (the user, Dec 20: "other non affected models
//! should be able to run independently even if a dependent model is down").
//!
//! A shared server (`--socket`, `--ui`, `--http`) over a models folder answers at once and opens
//! its models one at a time, the smallest first, on a thread of its own; each is served as soon
//! as it is ready. The same thread opens a large model again after a failed call (hub.rs
//! `reopen_broken`), or one that was down (the Explorer's Try again).
//!
//! A model whose links read one that is still opening waits for it, so a start never serves
//! numbers from before it: models that read each other join together. A model whose source is
//! down joins without it and says so (hub.rs `model_warnings`).

use crate::hub::{fill_links_in, open_caught, ExitOnPanic, Hub, LinkLock, Slot};
use crate::log;
use crate::meta::normalise;
use parking_lot::{RwLock, RwLockUpgradableReadGuard, RwLockWriteGuard};
use serde_json::json;
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{mpsc, Arc};
use std::time::{Duration, Instant};

/// An opened model waiting for the models its links read.
struct Held {
    name: String,
    dir: PathBuf,
    slot: Slot,
    sources: Vec<String>,
}

/// The hub held against other writers, alone only to write (socket.rs `Split`, outside any call).
struct Beside<'a>(Option<RwLockUpgradableReadGuard<'a, Hub>>);

impl LinkLock for Beside<'_> {
    fn hub(&self) -> &Hub {
        self.0.as_ref().expect("held")
    }
    fn alone<R>(&mut self, f: impl FnOnce(&mut Hub) -> R) -> R {
        let mut w = RwLockUpgradableReadGuard::upgrade(self.0.take().expect("held"));
        w.absorb_fresh();
        let r = f(&mut w);
        self.0 = Some(RwLockWriteGuard::downgrade_to_upgradable(w));
        r
    }
}

/// Open `first` (a folder's models) beside the calls `hub` answers, then whatever it asks for
/// later; `ready` is called once, when every one of `first` is served or down.
pub fn start(hub: Arc<RwLock<Hub>>, folder: PathBuf, first: Vec<(String, PathBuf)>, ready: impl FnOnce(&Hub) + Send + 'static) {
    let (to, asked) = mpsc::channel::<PathBuf>();
    hub.write().set_opener(to);
    let run = move || {
        // Smallest first, so that a large model keeps none of the others waiting.
        let mut first: Vec<(u64, (String, PathBuf))> = first.into_iter().map(|m| (crate::startup::bytes_under(&m.1), m)).collect();
        first.sort_by_key(|(bytes, _)| *bytes);
        let first: Vec<(String, PathBuf)> = first.into_iter().map(|(_, m)| m).collect();
        let links = !hub.read().safe();
        let mut progress = crate::startup::Progress::begin(&folder, &first, links);
        let mut held = Vec::new();
        for (i, (_, dir)) in first.iter().enumerate() {
            progress.step(i);
            open(&hub, &mut held, dir);
            progress.finished(i);
        }
        if links {
            progress.step(first.len());
            progress.finished(first.len());
        }
        progress.done();
        ready(&hub.read());
        while let Ok(dir) = asked.recv() {
            open(&hub, &mut held, &dir);
        }
    };
    if let Err(e) = std::thread::Builder::new().name("niisa-open".into()).spawn(run) {
        log::event(log::Level::Error, "fatal", json!({"problem": format!("the thread that opens models did not start: {e}"), "exit_code": 1}));
        std::process::exit(1);
    }
}

/// Open one model, then serve it and any that waited for it.
fn open(hub: &RwLock<Hub>, held: &mut Vec<Held>, dir: &Path) {
    let t = Instant::now();
    let (name, durable) = { let h = hub.read(); (h.away_name(dir), h.saves()) };
    if let Ok(secs) = std::env::var("NIISA_TEST_SLOW_OPEN") {
        // tests: MODEL=SECONDS, an opening that takes a known time
        if let Some(s) = secs.split_once('=').filter(|(m, _)| *m == name).and_then(|(_, s)| s.parse::<f64>().ok()) {
            std::thread::sleep(Duration::from_secs_f64(s));
        }
    }
    match open_caught(dir, durable) {
        Ok(slot) => {
            log::event(log::Level::Info, "model_opened", json!({"model": name, "seconds": t.elapsed().as_secs_f64()}));
            held.push(Held { name, dir: dir.to_path_buf(), sources: slot.link_models(), slot });
        }
        Err(problem) => hub.write().went_down(dir, problem, t),
    }
    // Those that read no model still being opened, but for each other.
    let opening: HashSet<String> = hub.read().opening().iter().map(|n| normalise(n)).collect();
    let mut go: Vec<bool> = held.iter().map(|_| true).collect();
    loop {
        let with: HashSet<String> = held.iter().zip(&go).filter(|(_, g)| **g).map(|(h, _)| normalise(&h.name)).collect();
        let stays = held.iter().enumerate().position(|(i, h)| go[i] && h.sources.iter().map(|s| normalise(s)).any(|s| opening.contains(&s) && !with.contains(&s)));
        match stays {
            Some(i) => go[i] = false,
            None => break,
        }
    }
    let mut ready = Vec::new();
    for (h, g) in std::mem::take(held).into_iter().zip(go) {
        if g { ready.push(h) } else { held.push(h) }
    }
    if !ready.is_empty() {
        serve(hub, ready);
    }
}

/// Opened models join the hub; calls to them wait until their links are filled, which other
/// models' readers do not wait for.
fn serve(hub: &RwLock<Hub>, ready: Vec<Held>) {
    let _crash_only = ExitOnPanic;
    let t = Instant::now();
    let dirs: Vec<PathBuf> = ready.iter().map(|h| h.dir.clone()).collect();
    let names: Vec<String> = ready.iter().map(|h| h.name.clone()).collect();
    let mut l = Beside(Some(hub.upgradable_read()));
    l.alone(|h| ready.into_iter().for_each(|m| h.join(m.slot, m.dir)));
    if !l.hub().safe() {
        let r = fill_links_in(&mut l);
        l.hub().log_fill(&r);
        log::event(log::Level::Info, "links_filled", json!({"models": names, "seconds": t.elapsed().as_secs_f64()}));
    }
    l.alone(|h| h.links_filled(&dirs));
}

static WAITING: AtomicUsize = AtomicUsize::new(0);

/// Whether any model may be opening. Read without the hub's lock: a call that waited for the
/// lock here would not show in the Engine view as waiting, nor in the log (sessions.rs `held`).
static OPENING: AtomicBool = AtomicBool::new(false);

pub fn set_opening(now: bool) {
    OPENING.store(now, Ordering::SeqCst);
}

/// Hold a call for a moment when the model it needs is still opening, so that small models at a
/// start cost an agent a pause, not a refusal: at most 10 s for a named model, `unnamed`
/// otherwise (NIISA_OPENING_WAIT_SECS sets both). Never more than half the call threads, so
/// that calls to open models always find one.
pub fn wait(hub: &RwLock<Hub>, tool: &str, model: Option<&str>, unnamed: Duration) {
    if !OPENING.load(Ordering::SeqCst) || matches!(tool, "" | "initialize" | "ping" | "tools/list" | "guide" | "server_log") || !hub.read().still_opening(model) {
        return;
    }
    let set = std::env::var("NIISA_OPENING_WAIT_SECS").ok().and_then(|v| v.parse::<f64>().ok()).map(Duration::from_secs_f64);
    let most = set.unwrap_or(if model.is_some_and(|m| !m.is_empty()) { Duration::from_secs(10) } else { unnamed });
    if WAITING.fetch_add(1, Ordering::Relaxed) < (crate::socket::call_threads() / 2).max(1) {
        let t = Instant::now();
        while t.elapsed() < most && hub.read().still_opening(model) {
            std::thread::sleep(Duration::from_millis(20));
        }
    }
    WAITING.fetch_sub(1, Ordering::Relaxed);
}
