// SPDX-License-Identifier: AGPL-3.0-only
//! What this build is and where its source is: the version, the commit it was built from
//! (build.rs), the licence and a link to the matching source. Shown by `niisa --version`, the MCP
//! handshake (serverInfo), the Explorer and Niisa Control.
//!
//! The AGPL (section 13) asks whoever runs a modified niisa for others over a network to offer
//! them the modified source. Set NIISA_SOURCE_URL (when building, or when starting the server)
//! to point every one of these links at your own source.
use serde_json::{json, Value};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
pub const LICENSE: &str = "AGPL-3.0-only";
const DEFAULT_SOURCE: &str = "https://github.com/niisa-io/niisa";

/// The full commit this binary was built from, or "" when it was built outside git.
pub fn commit() -> &'static str {
    env!("NIISA_COMMIT")
}

fn short() -> &'static str {
    let c = commit();
    &c[..c.len().min(12)]
}

/// The source link: NIISA_SOURCE_URL when the server starts, else when it was built, else the
/// public repository at the exact commit.
pub fn source_url() -> String {
    let given = std::env::var("NIISA_SOURCE_URL").ok().or_else(|| option_env!("NIISA_SOURCE_URL").map(String::from));
    match given.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) {
        Some(s) => s,
        None if commit().is_empty() => DEFAULT_SOURCE.to_string(),
        None => format!("{DEFAULT_SOURCE}/tree/{}", commit()),
    }
}

/// "niisa 0.1.0" with the commit when known: "niisa 0.1.0 (1a2b3c4d5e6f)".
pub fn version_line() -> String {
    if commit().is_empty() { format!("niisa {VERSION}") } else { format!("niisa {VERSION} ({})", short()) }
}

/// The lines `niisa --version` prints.
pub fn version_text() -> String {
    format!("{}\nLicensed under the GNU AGPL v3 only ({LICENSE}), without warranty.\nSource: {}\n", version_line(), source_url())
}

/// The MCP serverInfo: the spec's name and version, plus the licence and source link.
pub fn server_info(spec: &Value) -> Value {
    let mut v = spec.clone();
    if let Some(o) = v.as_object_mut() {
        o.insert("license".into(), json!(LICENSE));
        o.insert("source".into(), json!(source_url()));
        if !commit().is_empty() {
            o.insert("commit".into(), json!(commit()));
        }
    }
    v
}

fn esc(s: &str) -> String {
    s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('"', "&quot;")
}

/// A page with its `<!--about-->` marker replaced by a link to this build's source: the version
/// and "Source" on the page, the licence in its hover text (the user, Dec 23).
pub fn page(html: &str, class: &str) -> String {
    let url = source_url();
    let href = if url.starts_with("https://") || url.starts_with("http://") { esc(&url) } else { "#".to_string() };
    let link = format!(
        "<a class=\"{class}\" href=\"{href}\" target=\"_blank\" rel=\"noopener\" title=\"Licensed under the GNU AGPL v3 only, without warranty. The source of this version: {}\">{} · Source</a>",
        esc(&url), esc(&version_line()));
    html.replacen("<!--about-->", &link, 1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn page_replaces_the_marker_once_and_escapes() {
        let p = page("<header><!--about--></header>", "x");
        assert!(!p.contains("<!--about-->"));
        assert!(p.contains(" · Source</a>"));
        assert!(!p.contains("AGPL-3.0-only · Source"), "the licence is in the hover text only");
        assert!(p.contains("title=\"Licensed under the GNU AGPL v3 only"));
        assert!(p.contains("href=\"https://"));
    }

    #[test]
    fn server_info_keeps_the_spec() {
        let v = server_info(&json!({"name": "niisa", "version": "0.1.0"}));
        assert_eq!(v["name"], "niisa");
        assert_eq!(v["license"], LICENSE);
        assert!(v["source"].as_str().unwrap().starts_with("http"));
    }
}
