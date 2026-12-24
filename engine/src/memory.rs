// SPDX-License-Identifier: AGPL-3.0-only
//! The server's memory and its limit, for admission (stage plan 8a.6, from milestone 9): a call
//! that would take the process past the limit is refused before it starts, rather than the
//! operating system stopping the server part way through.
//!
//! The limit: `NIISA_MEMORY_LIMIT` (bytes, or with K, M, G or T, or a percentage of physical
//! memory such as `50%`), otherwise 80% of physical memory or the container's limit if lower.

/// The memory the process holds now (resident), in bytes; 0 if unknown.
pub fn resident_bytes() -> u64 {
    #[cfg(target_os = "macos")]
    unsafe {
        let mut info: libc::proc_taskinfo = std::mem::zeroed();
        let size = std::mem::size_of::<libc::proc_taskinfo>() as libc::c_int;
        let got = libc::proc_pidinfo(libc::getpid(), libc::PROC_PIDTASKINFO, 0, &mut info as *mut _ as *mut libc::c_void, size);
        if got == size {
            return info.pti_resident_size;
        }
        0
    }
    #[cfg(not(target_os = "macos"))]
    {
        let page = unsafe { libc::sysconf(libc::_SC_PAGESIZE) }.max(0) as u64;
        std::fs::read_to_string("/proc/self/statm")
            .ok()
            .and_then(|s| s.split_whitespace().nth(1).and_then(|r| r.parse::<u64>().ok()))
            .map_or(0, |pages| pages * page)
    }
}

/// Physical memory, in bytes; 0 if unknown.
pub fn physical_bytes() -> u64 {
    let (pages, page) = unsafe { (libc::sysconf(libc::_SC_PHYS_PAGES), libc::sysconf(libc::_SC_PAGESIZE)) };
    if pages <= 0 || page <= 0 {
        return 0;
    }
    pages as u64 * page as u64
}

/// A container's memory limit (cgroup v2 or v1), if one is set.
fn container_bytes() -> Option<u64> {
    ["/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"]
        .iter()
        .find_map(|p| std::fs::read_to_string(p).ok()?.trim().parse::<u64>().ok())
        .filter(|&b| b > 0 && b < (1 << 60))
}

/// A size as `NIISA_MEMORY_LIMIT` writes it: bytes, a number with K, M, G or T (powers of
/// 1024), or a percentage of physical memory.
pub fn parse_size(text: &str, physical: u64) -> Option<u64> {
    let t = text.trim();
    if let Some(p) = t.strip_suffix('%') {
        let pct: f64 = p.trim().parse().ok().filter(|v: &f64| *v > 0.0 && *v <= 100.0)?;
        return Some((physical as f64 * pct / 100.0) as u64);
    }
    let upper = t.to_ascii_uppercase();
    let upper = upper.strip_suffix('B').unwrap_or(&upper);
    let (number, unit) = match upper.chars().last()? {
        'K' => (&upper[..upper.len() - 1], 1u64 << 10),
        'M' => (&upper[..upper.len() - 1], 1 << 20),
        'G' => (&upper[..upper.len() - 1], 1 << 30),
        'T' => (&upper[..upper.len() - 1], 1 << 40),
        _ => (upper, 1),
    };
    let v: f64 = number.trim().parse().ok().filter(|v: &f64| *v > 0.0)?;
    Some((v * unit as f64) as u64)
}

/// The memory limit and where it comes from.
pub fn limit() -> (u64, String) {
    let physical = physical_bytes();
    if let Ok(text) = std::env::var("NIISA_MEMORY_LIMIT") {
        if let Some(b) = parse_size(&text, physical) {
            return (b, format!("NIISA_MEMORY_LIMIT={}", text.trim()));
        }
    }
    let share = physical / 10 * 8;
    match container_bytes() {
        Some(c) if c < share || share == 0 => (c, "the container's memory limit".into()),
        _ => (share, "80% of physical memory".into()),
    }
}

pub fn mb(bytes: u64) -> u64 {
    (bytes + (1 << 19)) >> 20
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sizes() {
        let g = 1u64 << 30;
        assert_eq!(parse_size("2G", 16 * g), Some(2 * g));
        assert_eq!(parse_size("512mb", 16 * g), Some(512 << 20));
        assert_eq!(parse_size("1.5g", 16 * g), Some(3 * g / 2));
        assert_eq!(parse_size("1000", 16 * g), Some(1000));
        assert_eq!(parse_size("50%", 16 * g), Some(8 * g));
        assert_eq!(parse_size("0", 16 * g), None);
        assert_eq!(parse_size("lots", 16 * g), None);
        assert_eq!(parse_size("150%", 16 * g), None);
        assert!(resident_bytes() > 0 && physical_bytes() > 0);
        assert!(footprint_bytes() > 1 << 20, "footprint {}", footprint_bytes());
    }
}

extern "C" {
    // mimalloc (the global allocator, main.rs): free and return the pages no allocation uses.
    fn mi_collect(force: bool);
}

/// Hand memory freed by a big release (a sandbox discarded, committed or refreshed, a big write
/// done) back to the operating system. mimalloc keeps freed pages for reuse; after a 425,520-cell
/// spread the heap was back to where it started on discard but the process kept every page
/// (Dec 5, on the test server: 469 MB resident on a small model, 49 MB after this), and admission counts
/// resident memory. It takes milliseconds (34 ms with a 6 GB heap). NIISA_KEEP_FREED=1 skips it
/// (to measure without it).
pub fn release_freed() {
    if std::env::var("NIISA_KEEP_FREED").is_ok_and(|v| v == "1") {
        return;
    }
    unsafe { mi_collect(true) };
}

/// The memory macOS counts against the process (its physical footprint: resident plus
/// compressed), in bytes; elsewhere the resident memory.
pub fn footprint_bytes() -> u64 {
    #[cfg(target_os = "macos")]
    unsafe {
        let mut info: libc::rusage_info_v2 = std::mem::zeroed();
        // The buffer argument is the info struct itself (C: (rusage_info_t *)&info).
        let buf = &mut info as *mut libc::rusage_info_v2 as *mut libc::rusage_info_t;
        if libc::proc_pid_rusage(libc::getpid(), libc::RUSAGE_INFO_V2, buf) == 0 && info.ri_phys_footprint > 0 {
            return info.ri_phys_footprint;
        }
        resident_bytes()
    }
    #[cfg(not(target_os = "macos"))]
    {
        resident_bytes()
    }
}

/// CPU time the process has used (user and system), in seconds.
pub fn cpu_seconds() -> f64 {
    unsafe {
        let mut u: libc::rusage = std::mem::zeroed();
        if libc::getrusage(libc::RUSAGE_SELF, &mut u) != 0 {
            return 0.0;
        }
        let t = |v: libc::timeval| v.tv_sec as f64 + v.tv_usec as f64 / 1e6;
        t(u.ru_utime) + t(u.ru_stime)
    }
}
