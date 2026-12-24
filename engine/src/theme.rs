// SPDX-License-Identifier: AGPL-3.0-only
//! The colour theme of Niisa Explorer and Niisa Control (the user, Dec 23: six themes, chosen in
//! either page). One word in one file, `~/.local/niisa/theme` (NIISA_THEME_FILE moves it), so
//! both pages, served by different processes, show the same theme, and it survives restarts and
//! upgrades. The colours themselves are in ui.css and control.html (scripts/themes.py).
use std::path::PathBuf;

/// The themes, the default first.
pub const THEMES: [&str; 6] = ["green", "blue", "purple", "orange", "monochrome", "dark"];

pub fn path() -> PathBuf {
    if let Ok(p) = std::env::var("NIISA_THEME_FILE") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into())).join(".local/niisa/theme")
}

/// The theme in use: the file's word when it names a theme, else green.
pub fn current() -> &'static str {
    let word = std::fs::read_to_string(path()).unwrap_or_default();
    let word = word.trim().to_ascii_lowercase();
    THEMES.iter().copied().find(|t| *t == word).unwrap_or(THEMES[0])
}

/// Choose a theme (written whole, then renamed into place).
pub fn set(name: &str) -> Result<&'static str, String> {
    let name = name.trim().to_ascii_lowercase();
    let Some(t) = THEMES.iter().copied().find(|t| *t == name) else {
        return Err(format!("'{name}' is not a theme; the themes are {}.", THEMES.join(", ")));
    };
    let p = path();
    if let Some(d) = p.parent() {
        std::fs::create_dir_all(d).map_err(|e| format!("{}: {e}", d.display()))?;
    }
    let tmp = p.with_extension("tmp");
    std::fs::write(&tmp, format!("{t}\n")).map_err(|e| format!("{}: {e}", tmp.display()))?;
    std::fs::rename(&tmp, &p).map_err(|e| format!("{}: {e}", p.display()))?;
    Ok(t)
}

/// A page with the theme in use on its <html> element, so it opens in that theme.
pub fn page(html: &str) -> String {
    html.replacen("<html lang=\"en\">", &format!("<html lang=\"en\" data-theme=\"{}\">", current()), 1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn page_marks_the_html_element_once() {
        let p = page("<!DOCTYPE html>\n<html lang=\"en\">\n<body><html lang=\"en\"></body>");
        assert_eq!(p.matches("data-theme=").count(), 1);
        assert!(THEMES.iter().any(|t| p.contains(&format!("data-theme=\"{t}\""))));
    }

    #[test]
    fn green_is_the_default_and_first() {
        assert_eq!(THEMES[0], "green");
    }
}
