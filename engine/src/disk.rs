// SPDX-License-Identifier: AGPL-3.0-only
//! Room on the disk (the user, Dec 20, after the full-disk test: 78 of 78 kept every acknowledged
//! commit, but one commit that could not be saved stopped the whole server).
//!
//! A commit is refused, changing nothing, when the model's disk has less than `floor` free or
//! would have after it (`room`); reads and work in sandboxes go on. What the check cannot see
//! coming (another program filling the disk in between) is `persist::fatal`: the one model is
//! opened again as its last commit left it, the others are not touched.

use crate::api::ApiError;
use std::path::Path;

const MB: u64 = 1 << 20;

/// Free space below which commits are refused: NIISA_MIN_FREE_MB, 100 unless set (0: no check).
fn floor() -> u64 {
    std::env::var("NIISA_MIN_FREE_MB").ok().and_then(|v| v.trim().parse::<u64>().ok()).unwrap_or(100).saturating_mul(MB)
}

/// Bytes this user may still write on the disk that holds `dir`; None when it cannot be told.
pub fn free(dir: &Path) -> Option<u64> {
    use std::os::unix::ffi::OsStrExt;
    let path = std::ffi::CString::new(dir.as_os_str().as_bytes()).ok()?;
    let mut st: libc::statvfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statvfs(path.as_ptr(), &mut st) } != 0 {
        return None;
    }
    #[allow(clippy::unnecessary_cast)] // the fields' types differ between systems
    Some((st.f_bavail as u64).saturating_mul(st.f_frsize as u64))
}

fn mb(bytes: u64) -> String {
    format!("{} MB", bytes / MB)
}

/// Why a commit that writes about `bytes` is refused now, if it is.
pub fn low(dir: &Path, bytes: u64) -> Option<String> {
    let floor = floor();
    if floor == 0 {
        return None;
    }
    let free = free(dir)?;
    if free < floor {
        return Some(format!("The disk that holds this model is nearly full ({} free; niisa stops saving below {}).", mb(free), mb(floor)));
    }
    if free - floor < bytes {
        return Some(format!("This change needs about {} on disk, and the disk that holds this model has {} free, of which niisa keeps {} clear.", mb(bytes + MB), mb(free), mb(floor)));
    }
    None
}

/// Refuse a commit the disk has no room for, before it changes anything.
pub fn room(dir: &Path, bytes: u64) -> Result<(), ApiError> {
    match low(dir, bytes) {
        None => Ok(()),
        Some(why) => Err(ApiError {
            kind: "DiskFull",
            problem: format!("{why} Nothing was changed."),
            options: vec![],
            suggestion: Some("Reads and work in a sandbox go on as usual, and an open sandbox keeps its changes. Tell the person running the server to free space on that disk; then make this call again.".into()),
        }),
    }
}
