// SPDX-License-Identifier: AGPL-3.0-only
//! Build script: records the source commit this binary is built from (NIISA_COMMIT), so
//! `niisa --version`, the MCP handshake, the Explorer and Niisa Control can link to the exact
//! source (src/about.rs). A NIISA_COMMIT set in the environment wins (the Docker build has no
//! .git); otherwise git is asked; outside a git checkout it is left empty.
use std::process::Command;

fn git(args: &[&str]) -> Option<String> {
    let out = Command::new("git").args(args).output().ok()?;
    if !out.status.success() {
        return None;
    }
    let s = String::from_utf8(out.stdout).ok()?.trim().to_string();
    (!s.is_empty()).then_some(s)
}

fn main() {
    println!("cargo:rerun-if-env-changed=NIISA_COMMIT");
    println!("cargo:rerun-if-env-changed=NIISA_SOURCE_URL");
    let given = std::env::var("NIISA_COMMIT").ok().map(|s| s.trim().to_string()).filter(|s| !s.is_empty());
    let commit = given.or_else(|| {
        // Build again when HEAD moves: a commit, a checkout or a reset all write logs/HEAD.
        for p in ["HEAD", "logs/HEAD"] {
            if let Some(path) = git(&["rev-parse", "--git-path", p]) {
                println!("cargo:rerun-if-changed={path}");
            }
        }
        git(&["rev-parse", "HEAD"])
    });
    let commit: String = commit.unwrap_or_default().chars().filter(|c| c.is_ascii_hexdigit()).take(40).collect();
    println!("cargo:rustc-env=NIISA_COMMIT={commit}");
}
