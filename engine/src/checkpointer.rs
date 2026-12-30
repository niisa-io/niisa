// SPDX-License-Identifier: AGPL-3.0-only
//! Checkpoints give way to writes (the user, Dec 29). A commit that makes a checkpoint due only
//! marks it wanted; the checkpoint is made at the next quiet moment, when no write has run for
//! `quiet()`, and a write that arrives while it runs makes it stop between its steps (persist.rs
//! `checkpoint_giving_way`) and go again later. Nothing is at risk meanwhile: the log holds every
//! commit. Once the log is four times its checkpoint size, a checkpoint no longer gives way.
//!
//! The shared server (socket, HTTP, the Explorer) makes it on a thread of its own (`start`);
//! the single-threaded stdio server makes it between requests, giving way to a request waiting on
//! stdin (hub.rs `Hub::serve`).

use parking_lot::RwLock;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant};

use crate::hub::Hub;

/// Writes waiting for the hub or running.
static WRITERS: AtomicUsize = AtomicUsize::new(0);
/// When the last write ended, in milliseconds since `EPOCH`.
static LAST_WRITE: AtomicU64 = AtomicU64::new(0);
static EPOCH: OnceLock<Instant> = OnceLock::new();
static RUNNING: AtomicBool = AtomicBool::new(false);
static WANTED: (Mutex<bool>, Condvar) = (Mutex::new(false), Condvar::new());

fn now_ms() -> u64 {
    EPOCH.get_or_init(Instant::now).elapsed().as_millis() as u64
}

/// How long writes must have been quiet before a checkpoint starts (NIISA_CHECKPOINT_QUIET_MS,
/// default 300 ms: an agent's next call after thinking comes later; a script's back-to-back
/// calls go first).
pub fn quiet() -> Duration {
    Duration::from_millis(std::env::var("NIISA_CHECKPOINT_QUIET_MS").ok().and_then(|v| v.parse().ok()).unwrap_or(300))
}

/// Whether checkpoints give way at all: not with NIISA_CHECKPOINT_BEFORE_ANSWER=1, and not with
/// NIISA_CHECKPOINT_QUIET_MS=0, which keeps the way before Dec 29 (a checkpoint made right after
/// the answer, before the next call; the tests use it, to know when files are written).
pub fn giving_way() -> bool {
    !crate::socket::checkpoint_before_answer() && !quiet().is_zero()
}

/// Held by a write from before it waits for the hub until it is done.
pub struct Writing;

pub fn writing() -> Writing {
    WRITERS.fetch_add(1, Ordering::SeqCst);
    Writing
}

impl Drop for Writing {
    fn drop(&mut self) {
        LAST_WRITE.store(now_ms(), Ordering::SeqCst);
        WRITERS.fetch_sub(1, Ordering::SeqCst);
    }
}

/// A write is waiting or running: a checkpoint gives way.
pub fn write_waiting() -> bool {
    WRITERS.load(Ordering::SeqCst) > 0
}

fn quiet_left() -> Option<Duration> {
    if write_waiting() {
        return Some(Duration::from_millis(20));
    }
    let since = Duration::from_millis(now_ms().saturating_sub(LAST_WRITE.load(Ordering::SeqCst)));
    quiet().checked_sub(since).filter(|d| !d.is_zero())
}

/// Whether the shared server's checkpoint thread runs (checkpoints are then left to it).
pub fn running() -> bool {
    RUNNING.load(Ordering::SeqCst)
}

/// A commit made a checkpoint due: the thread makes it at the next quiet moment.
pub fn wanted() {
    let (m, c) = &WANTED;
    *m.lock().unwrap_or_else(|p| p.into_inner()) = true;
    c.notify_one();
}

/// Start the shared server's checkpoint thread (once).
pub fn start(hub: Arc<RwLock<Hub>>) {
    if !giving_way() || RUNNING.swap(true, Ordering::SeqCst) {
        return;
    }
    now_ms();
    std::thread::Builder::new().name("checkpoints".into()).spawn(move || loop {
        {
            let (m, c) = &WANTED;
            let mut w = m.lock().unwrap_or_else(|p| p.into_inner());
            while !*w {
                w = c.wait(w).unwrap_or_else(|p| p.into_inner());
            }
            *w = false;
        }
        loop {
            while let Some(left) = quiet_left() {
                std::thread::sleep(left.min(Duration::from_millis(100)));
            }
            // Held while it runs, so a stop signal waits for it (log.rs), as for a call.
            let busy = crate::log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
            let held = crate::sessions::hold_upgradable(&hub, None, "checkpoint", None);
            if write_waiting() {
                continue; // one came in while it waited for the hub
            }
            let mut split = crate::socket::Split(Some(held));
            let gave_way = crate::hub::checkpoints_in(&mut split, &write_waiting);
            drop(split);
            drop(busy);
            if !gave_way {
                break;
            }
        }
    }).expect("the checkpoint thread starts");
}

/// The stdio server: whether a request is waiting on stdin (read through `input`), waiting up
/// to `wait` for one.
pub fn input_waiting(input: &std::io::BufReader<&std::fs::File>, wait: Duration) -> bool {
    if !input.buffer().is_empty() {
        return true;
    }
    let mut fd = libc::pollfd { fd: 0, events: libc::POLLIN, revents: 0 };
    // SAFETY: one valid pollfd for the process's stdin.
    let n = unsafe { libc::poll(&mut fd, 1, wait.as_millis().min(i32::MAX as u128) as i32) };
    n > 0
}
