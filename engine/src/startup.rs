// SPDX-License-Identifier: AGPL-3.0-only
//! A models folder's start-up, step by step, for Niisa Control's progress bar (the user, Dec 8:
//! "a green line that builds with a percentage to show the server load progress ... how long the
//! load has been running for and how much time it has left").
//!
//! The server writes FOLDER/logs/startup.json as it goes: one step per model it opens (with the
//! bytes of its engine folder) and one for filling the links between them, each with the seconds
//! it took once done, and the seconds each took at the start before (`last_seconds`). The control
//! page reads it and works out how far along the start is (`estimate`): a step's share is the
//! time it took last time, or, for a step with no last time, its bytes at the pace of those that
//! have one. So the time left is an estimate from the last start, said as "about".

use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

pub const FILE: &str = "startup.json";

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64())
}

/// The bytes of the files under a folder.
pub fn bytes_under(dir: &Path) -> u64 {
    let Ok(entries) = std::fs::read_dir(dir) else { return 0 };
    entries.flatten().map(|e| match e.file_type() {
        Ok(t) if t.is_dir() => bytes_under(&e.path()),
        Ok(t) if t.is_file() => e.metadata().map_or(0, |m| m.len()),
        _ => 0,
    }).sum()
}

/// How many of a start's slowest rules its `start_phases` event names.
const SLOWEST: usize = 15;

/// Where one model's opening spends its time (restart, step 3b): each phase's seconds, the cores
/// it kept busy (the process's CPU time over the time passed; models open one at a time) and the
/// memory held after it. Timing only: nothing reads it back.
#[derive(Default)]
struct Opening {
    phases: Vec<Value>,
    rules: Vec<(f64, Value)>,
}

thread_local! {
    /// The opening under way on this thread; None otherwise, so engines built later (sandboxes,
    /// structure changes) record nothing.
    static OPENING: std::cell::RefCell<Option<Opening>> = const { std::cell::RefCell::new(None) };
}

/// The time and the process's CPU time at a phase's start.
pub struct Lap {
    t: std::time::Instant,
    cpu: f64,
}

impl Lap {
    pub fn start() -> Lap {
        Lap { t: std::time::Instant::now(), cpu: crate::memory::cpu_seconds() }
    }

    fn figures(&self) -> (f64, Value) {
        let s = self.t.elapsed().as_secs_f64();
        let round = |x: f64, by: f64| (x * by).round() / by;
        let cores = if s > 0.0 { (crate::memory::cpu_seconds() - self.cpu) / s } else { 0.0 };
        (s, json!({"seconds": round(s, 1000.0), "cores": round(cores, 10.0)}))
    }

    /// A phase of the opening ends here, and the next begins.
    pub fn phase(&mut self, name: &str) {
        OPENING.with_borrow_mut(|o| {
            let Some(o) = o else { return };
            let mut v = self.figures().1;
            v["phase"] = json!(name);
            v["rss_mb"] = json!(crate::memory::resident_bytes() >> 20);
            o.phases.push(v);
        });
        *self = Lap::start();
    }

    /// A rule worked out, from this lap's start to now.
    pub fn rule(&self, cube: &str, rule: &str, cells: usize) {
        OPENING.with_borrow_mut(|o| {
            let Some(o) = o else { return };
            let (s, mut v) = self.figures();
            v["cube"] = json!(cube);
            v["rule"] = json!(rule);
            v["cells"] = json!(cells);
            o.rules.push((s, v));
        });
    }
}

/// A model's opening, its phases recorded and logged as one `start_phases` event once it is open.
pub fn opening<T>(dir: &Path, open: impl FnOnce() -> Result<T, String>) -> Result<T, String> {
    let whole = Lap::start();
    OPENING.set(Some(Opening::default()));
    let r = open();
    let seen = OPENING.take();
    if let (Ok(_), Some(mut o)) = (&r, seen) {
        o.rules.sort_by(|a, b| b.0.total_cmp(&a.0));
        let mut v = whole.figures().1;
        v["dir"] = json!(dir.display().to_string());
        v["phases"] = json!(o.phases);
        v["rules"] = json!(o.rules.len());
        v["slowest_rules"] = o.rules.into_iter().take(SLOWEST).map(|r| r.1).collect();
        crate::log::event(crate::log::Level::Info, "start_phases", v);
    }
    r
}

pub struct Progress {
    path: PathBuf,
    doc: Value,
    step_started: f64,
}

impl Progress {
    /// A start of the models in `steps` (name, engine folder) and, with `links`, the links
    /// between them, written at once; the seconds of each at the start before come from the
    /// file that start left.
    pub fn begin(folder: &Path, steps: &[(String, PathBuf)], links: bool) -> Progress {
        let path = folder.join("logs").join(FILE);
        let before: Value = std::fs::read(&path).ok().and_then(|b| serde_json::from_slice(&b).ok()).unwrap_or(Value::Null);
        let last = |name: &str, kind: &str| -> Value {
            before["steps"].as_array().into_iter().flatten()
                .find(|s| s["name"] == json!(name) && s["kind"] == json!(kind))
                .map(|s| if s["seconds"].is_number() { s["seconds"].clone() } else { s["last_seconds"].clone() })
                .unwrap_or(Value::Null)
        };
        let mut list: Vec<Value> = steps.iter().map(|(name, dir)| json!({
            "name": name, "kind": "model", "bytes": bytes_under(dir), "seconds": null, "last_seconds": last(name, "model")})).collect();
        if links {
            list.push(json!({"name": "links between models", "kind": "links", "bytes": 0, "seconds": null,
                             "last_seconds": last("links between models", "links")}));
        }
        let started = now();
        let p = Progress { path, doc: json!({"pid": std::process::id(), "started": started, "steps": list, "current": null,
                                              "current_started": null, "done": false}), step_started: started };
        p.write();
        p
    }

    /// Step `i` (in the order begin was given them) starts.
    pub fn step(&mut self, i: usize) {
        self.step_started = now();
        self.doc["current"] = json!(i);
        self.doc["current_started"] = json!(self.step_started);
        self.write();
    }

    /// Step `i` is done (opened, or not: either way it is behind).
    pub fn finished(&mut self, i: usize) {
        if let Some(s) = self.doc["steps"].get_mut(i) {
            s["seconds"] = json!(((now() - self.step_started) * 1000.0).round() / 1000.0);
        }
        self.doc["current"] = Value::Null;
        self.doc["current_started"] = Value::Null;
        self.write();
    }

    /// The start is over: the server serves.
    pub fn done(&mut self) {
        self.doc["done"] = json!(true);
        self.doc["seconds"] = json!(((now() - self.doc["started"].as_f64().unwrap_or(0.0)) * 1000.0).round() / 1000.0);
        self.write();
    }

    /// Written whole and renamed into place, so a reader never sees half of it. A failure to
    /// write only costs the progress bar.
    fn write(&self) {
        let Some(dir) = self.path.parent() else { return };
        let _ = std::fs::create_dir_all(dir);
        let tmp = self.path.with_extension("json.tmp");
        if std::fs::write(&tmp, self.doc.to_string()).is_ok() {
            let _ = std::fs::rename(&tmp, &self.path);
        }
    }
}

/// How far along the start `doc` (a startup.json) is at time `at`, for the control page: the
/// step running and its place, the percent done, the seconds since the start and, when there is
/// a basis for it, about how many are left. None once the start is over.
pub fn estimate(doc: &Value, at: f64) -> Option<Value> {
    if doc["done"] == json!(true) {
        return None;
    }
    let steps = doc["steps"].as_array()?;
    if steps.is_empty() {
        return None;
    }
    let started = doc["started"].as_f64()?;
    let num = |v: &Value| v.as_f64().filter(|x| x.is_finite() && *x >= 0.0);
    // This start's pace against the last one, from the steps done that took time both times.
    let (mut took, mut was) = (0.0, 0.0);
    for s in steps {
        if let (Some(a), Some(b)) = (num(&s["seconds"]), num(&s["last_seconds"])) {
            took += a;
            was += b;
        }
    }
    let pace = if was >= 2.0 { (took / was).clamp(0.25, 10.0) } else { 1.0 };
    // Seconds a byte took last time, for a step with no last time (a model new since).
    let (mut secs, mut bytes) = (0.0, 0.0);
    for s in steps {
        if let (Some(t), Some(b)) = (num(&s["last_seconds"]), num(&s["bytes"])) {
            if b > 0.0 {
                secs += t;
                bytes += b;
            }
        }
    }
    let per_byte = (bytes > 0.0).then(|| secs / bytes);
    let timed = steps.iter().all(|s| num(&s["last_seconds"]).is_some() || per_byte.is_some());
    // Each step's share: its time then (at this pace), or failing any time, its bytes.
    let share = |s: &Value| -> f64 {
        if timed {
            num(&s["last_seconds"]).map_or_else(|| num(&s["bytes"]).unwrap_or(0.0) * per_byte.unwrap_or(0.0), |t| t) * pace
        } else {
            num(&s["bytes"]).unwrap_or(0.0)
        }
    };
    let current = doc["current"].as_u64().map(|c| c as usize).filter(|&c| c < steps.len());
    let in_step = current.map_or(0.0, |_| (at - doc["current_started"].as_f64().unwrap_or(at)).max(0.0));
    let (mut total, mut behind, mut ahead, mut over) = (0.0, 0.0, 0.0, false);
    for (i, s) in steps.iter().enumerate() {
        let w = share(s).max(0.01);
        total += w;
        if s["seconds"].is_number() {
            behind += w;
        } else if Some(i) == current {
            if timed {
                // the time it is taking, not past the step's share: a step slower than last time
                // holds the bar short of the next step's
                let part = in_step.min(w * 0.97);
                behind += part;
                ahead += (w - in_step).max(0.0);
                over = in_step > w;
            }
        } else {
            ahead += w;
        }
    }
    let percent = (behind / total * 100.0).clamp(0.0, 99.0);
    let count = steps.len();
    let done = steps.iter().filter(|s| s["seconds"].is_number()).count();
    Some(json!({
        "step": current.map(|c| steps[c]["name"].clone()),
        "kind": current.map(|c| steps[c]["kind"].clone()),
        "number": current.map_or(done.min(count - 1), |c| c) + 1,
        "of": count,
        "percent": (percent * 10.0).round() / 10.0,
        "seconds": ((at - started).max(0.0)).round(),
        "left_seconds": if timed && !over { Some(ahead.round()) } else { None },
        "longer_than_last_time": over,
        "basis": if timed { "the last start" } else { "model sizes" },
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn doc(steps: Value, current: Option<usize>, current_started: f64) -> Value {
        json!({"pid": 1, "started": 1000.0, "steps": steps, "current": current, "current_started": current_started, "done": false})
    }

    #[test]
    fn the_last_start_gives_the_shares_and_the_time_left() {
        let steps = json!([
            {"name": "a", "kind": "model", "bytes": 100, "seconds": 10.0, "last_seconds": 10.0},
            {"name": "b", "kind": "model", "bytes": 900, "seconds": null, "last_seconds": 80.0},
            {"name": "links between models", "kind": "links", "bytes": 0, "seconds": null, "last_seconds": 10.0}]);
        let e = estimate(&doc(steps, Some(1), 1010.0), 1050.0).unwrap();
        assert_eq!(e["step"], "b");
        assert_eq!(e["number"], 2);
        assert_eq!(e["of"], 3);
        assert_eq!(e["seconds"], 50.0);
        assert_eq!(e["percent"], 50.0); // 10 done + 40 of b's 80, of 100
        assert_eq!(e["left_seconds"], 50.0); // 40 of b + 10 of the links
        assert_eq!(e["basis"], "the last start");
    }

    #[test]
    fn a_slower_start_scales_what_is_left() {
        let steps = json!([
            {"name": "a", "kind": "model", "bytes": 100, "seconds": 20.0, "last_seconds": 10.0},
            {"name": "b", "kind": "model", "bytes": 900, "seconds": null, "last_seconds": 30.0}]);
        let e = estimate(&doc(steps, Some(1), 1020.0), 1020.0).unwrap();
        assert_eq!(e["left_seconds"], 60.0); // b took 30 last time; this start goes at twice that
    }

    #[test]
    fn a_step_slower_than_last_time_says_so_and_stays_short_of_the_end() {
        let steps = json!([
            {"name": "a", "kind": "model", "bytes": 100, "seconds": null, "last_seconds": 10.0}]);
        let e = estimate(&doc(steps, Some(0), 1000.0), 1100.0).unwrap();
        assert_eq!(e["longer_than_last_time"], true);
        assert!(e["left_seconds"].is_null());
        assert!(e["percent"].as_f64().unwrap() < 99.0);
    }

    #[test]
    fn a_new_model_goes_by_its_size_at_the_pace_of_the_others() {
        let steps = json!([
            {"name": "a", "kind": "model", "bytes": 100, "seconds": 10.0, "last_seconds": 10.0},
            {"name": "new", "kind": "model", "bytes": 300, "seconds": null, "last_seconds": null}]);
        let e = estimate(&doc(steps, Some(1), 1010.0), 1010.0).unwrap();
        assert_eq!(e["left_seconds"], 30.0);
    }

    #[test]
    fn with_no_start_before_the_sizes_give_the_percent_and_no_time_left() {
        let steps = json!([
            {"name": "a", "kind": "model", "bytes": 100, "seconds": 3.0, "last_seconds": null},
            {"name": "b", "kind": "model", "bytes": 300, "seconds": null, "last_seconds": null}]);
        let e = estimate(&doc(steps, Some(1), 1003.0), 1010.0).unwrap();
        assert_eq!(e["percent"], 25.0);
        assert!(e["left_seconds"].is_null());
        assert_eq!(e["basis"], "model sizes");
    }

    #[test]
    fn a_finished_start_shows_nothing() {
        assert!(estimate(&json!({"done": true, "steps": [{"name": "a"}], "started": 1.0}), 2.0).is_none());
    }
}
