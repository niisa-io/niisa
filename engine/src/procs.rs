// SPDX-License-Identifier: AGPL-3.0-only
//! Facts about other processes, for `niisa status`, `stop`, `restart` and Niisa Control: read
//! from /proc on Linux, from `ps` where there is no /proc (macOS). Many Linux containers have no
//! `ps` at all, so on Linux it is never needed.

use std::process::Command;

/// True on Linux: /proc is there to read (`NIISA_NO_PROC=1` takes the `ps` path, for tests).
fn proc_fs() -> bool {
    std::env::var_os("NIISA_NO_PROC").is_none() && std::path::Path::new("/proc/self/stat").exists()
}

/// The fields of /proc/PID/stat after the command name: [0] is the state, [11] utime, [12] stime,
/// [19] starttime (fields 3, 14, 15 and 22 of proc(5)). The name may hold spaces and brackets,
/// so it is skipped up to the last ')'.
fn stat_fields(pid: i32) -> Option<Vec<String>> {
    let text = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let rest = &text[text.rfind(')')? + 1..];
    Some(rest.split_whitespace().map(String::from).collect())
}

fn ticks_per_second() -> f64 {
    let t = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if t > 0 { t as f64 } else { 100.0 }
}

/// Seconds since the process started, from /proc: the system's uptime less its start time.
fn proc_elapsed(pid: i32) -> Option<f64> {
    let start = stat_fields(pid)?.get(19)?.parse::<f64>().ok()? / ticks_per_second();
    let uptime = std::fs::read_to_string("/proc/uptime").ok()?.split_whitespace().next()?.parse::<f64>().ok()?;
    Some((uptime - start).max(0.0))
}

fn ps(args: &[&str]) -> Result<String, String> {
    let out = Command::new("ps").args(args).output().map_err(|e| format!("`ps` could not be run: {e}"))?;
    Ok(String::from_utf8_lossy(&out.stdout).to_string())
}

/// Every process: its id and its arguments. An error when they cannot be read at all (no /proc
/// and no `ps`), never an empty list in its place: an empty list reads as "no server running".
pub fn list() -> Result<Vec<(i32, Vec<String>)>, String> {
    if proc_fs() {
        let dir = std::fs::read_dir("/proc").map_err(|e| format!("/proc could not be read: {e}"))?;
        let mut found = Vec::new();
        for entry in dir.flatten() {
            let Some(pid) = entry.file_name().to_str().and_then(|n| n.parse::<i32>().ok()) else { continue };
            // a process that ended meanwhile, or another user's we may not read, is left out
            let Ok(raw) = std::fs::read(entry.path().join("cmdline")) else { continue };
            let args: Vec<String> = raw.split(|b| *b == 0).filter(|a| !a.is_empty()).map(|a| String::from_utf8_lossy(a).to_string()).collect();
            if !args.is_empty() {
                found.push((pid, args));
            }
        }
        return Ok(found);
    }
    let text = ps(&["-ax", "-ww", "-o", "pid=", "-o", "args="])
        .map_err(|e| format!("The running processes could not be listed: {e}, and there is no /proc."))?;
    Ok(text.lines().filter_map(|line| {
        let mut words = line.split_whitespace();
        let pid = words.next()?.parse::<i32>().ok()?;
        Some((pid, words.map(String::from).collect()))
    }).collect())
}

/// The process has exited and waits for its parent to collect it.
pub fn zombie(pid: i32) -> bool {
    if proc_fs() {
        return stat_fields(pid).is_some_and(|f| f.first().is_some_and(|s| s == "Z"));
    }
    ps(&["-o", "stat=", "-p", &pid.to_string()]).is_ok_and(|o| o.trim_start().starts_with('Z'))
}

/// Whole seconds since the process started.
pub fn elapsed(pid: i32) -> Option<u64> {
    if proc_fs() {
        return proc_elapsed(pid).map(|s| s as u64);
    }
    // ps's etime: [[dd-]hh:]mm:ss
    let text = ps(&["-o", "etime=", "-p", &pid.to_string()]).ok()?.trim().to_string();
    let (days, rest) = match text.split_once('-') {
        Some((d, r)) => (d.parse::<u64>().ok()?, r.to_string()),
        None => (0, text),
    };
    let parts: Vec<u64> = rest.split(':').map(|p| p.parse().ok()).collect::<Option<_>>()?;
    Some(days * 86_400 + parts.iter().fold(0, |a, p| a * 60 + p))
}

/// CPU % over the process's life (as `ps -o pcpu` gives it) and resident memory in KB.
pub fn figures(pid: i32) -> (Option<f64>, Option<f64>) {
    if proc_fs() {
        let cpu = stat_fields(pid).and_then(|f| Some(f.get(11)?.parse::<f64>().ok()? + f.get(12)?.parse::<f64>().ok()?))
            .zip(proc_elapsed(pid)).map(|(t, e)| if e > 0.0 { (t / ticks_per_second() / e * 1000.0).round() / 10.0 } else { 0.0 });
        let rss = std::fs::read_to_string(format!("/proc/{pid}/status")).ok().and_then(|s| {
            s.lines().find_map(|l| l.strip_prefix("VmRSS:")).and_then(|v| v.split_whitespace().next()?.parse::<f64>().ok())
        });
        return (cpu, rss);
    }
    let Ok(text) = ps(&["-o", "pcpu=,rss=", "-p", &pid.to_string()]) else { return (None, None) };
    let mut w = text.split_whitespace();
    (w.next().and_then(|c| c.parse().ok()), w.next().and_then(|r| r.parse().ok()))
}

#[cfg(test)]
mod tests {
    #[test]
    fn this_process_is_listed_and_counted() {
        let me = std::process::id() as i32;
        let all = super::list().unwrap();
        assert!(all.iter().any(|(p, args)| *p == me && !args.is_empty()));
        assert!(!super::zombie(me));
        assert!(super::elapsed(me).is_some());
        let (cpu, rss) = super::figures(me);
        assert!(cpu.is_some_and(|c| c >= 0.0));
        assert!(rss.is_some_and(|r| r > 0.0));
    }
}
