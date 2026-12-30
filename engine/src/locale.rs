// SPDX-License-Identifier: AGPL-3.0-only
//! The server's default locale (docs/display-formats.md, Locale): how Niisa Explorer shows numbers
//! and dates until a person chooses their own (kept in their browser). Chosen in Niisa Control;
//! one word in one file, `~/.local/niisa/locale` (NIISA_LOCALE_FILE moves it), next to the colour
//! theme, so both pages, served by different processes, agree, and it survives restarts and
//! upgrades. Until it is set it follows the computer's own locale, or en-US when that one is not
//! on the list. Agents choose per call (read_cells' locale); this changes nothing they read.
use std::path::PathBuf;

pub fn path() -> PathBuf {
    if let Ok(p) = std::env::var("NIISA_LOCALE_FILE") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into())).join(".local/niisa/locale")
}

/// A locale niisa shows, from a name such as "de-DE", "de_DE.UTF-8" or "en_AU".
pub fn known(name: &str) -> Option<&'static str> {
    let base = name.trim().split(['.', '@']).next().unwrap_or("").replace('_', "-");
    crate::formats::LOCALES.iter().map(|l| l.0).find(|l| l.eq_ignore_ascii_case(&base))
}

/// "none": no formats at all, values shown exactly as stored (the user, Dec 26). A choice for
/// the default and for each person in the Explorer; never the computer's.
pub const NONE: &str = "none";

/// known, or NONE for "none".
pub fn known_or_none(name: &str) -> Option<&'static str> {
    if name.trim().eq_ignore_ascii_case(NONE) { Some(NONE) } else { known(name) }
}

/// The computer's own locale, when it is one niisa shows: LC_ALL, LC_NUMERIC or LANG, else (on a
/// Mac, where apps started from the Dock have none of these) the system's AppleLocale.
fn computer() -> Option<&'static str> {
    for var in ["LC_ALL", "LC_NUMERIC", "LANG"] {
        if let Some(l) = std::env::var(var).ok().filter(|v| !v.trim().is_empty() && v != "C" && v != "POSIX") {
            return known(&l);
        }
    }
    if cfg!(target_os = "macos") {
        let out = std::process::Command::new("defaults").args(["read", "-g", "AppleLocale"]).output().ok()?;
        return known(&String::from_utf8_lossy(&out.stdout));
    }
    None
}

/// Whether the default was chosen (in the file) rather than followed from the computer.
pub fn chosen() -> Option<&'static str> {
    known_or_none(&std::fs::read_to_string(path()).unwrap_or_default())
}

/// The default locale: the file's when it names one niisa shows, else the computer's, else en-US.
pub fn current() -> &'static str {
    chosen().or_else(computer).unwrap_or(crate::formats::DEFAULT_LOCALE)
}

/// Choose the default (written whole, then renamed into place); "" goes back to following the computer.
pub fn set(name: &str) -> Result<&'static str, String> {
    let p = path();
    if name.trim().is_empty() {
        match std::fs::remove_file(&p) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(format!("{}: {e}", p.display())),
        }
        return Ok(current());
    }
    let Some(l) = known_or_none(name) else {
        return Err(format!("'{}' is not a locale niisa shows; the locales are {}, or none.", name.trim(), crate::formats::locale_names().join(", ")));
    };
    if let Some(d) = p.parent() {
        std::fs::create_dir_all(d).map_err(|e| format!("{}: {e}", d.display()))?;
    }
    let tmp = p.with_extension("tmp");
    std::fs::write(&tmp, format!("{l}\n")).map_err(|e| format!("{}: {e}", tmp.display()))?;
    std::fs::rename(&tmp, &p).map_err(|e| format!("{}: {e}", p.display()))?;
    Ok(l)
}

/// What the pages read: the default, whether it was chosen, and the locales to choose from.
pub fn json() -> serde_json::Value {
    serde_json::json!({"locale": current(), "chosen": chosen().is_some(), "locales": crate::formats::locale_names()})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_are_read_loosely() {
        assert_eq!(known("de_DE.UTF-8"), Some("de-DE"));
        assert_eq!(known("en_AU"), Some("en-AU"));
        assert_eq!(known(" fr-fr\n"), Some("fr-FR"));
        assert_eq!(known("ja_JP"), None);
        assert_eq!(known(""), None);
        assert_eq!(known("none"), None);
        assert_eq!(known_or_none(" None\n"), Some(NONE));
    }
}
