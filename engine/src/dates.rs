// SPDX-License-Identifier: AGPL-3.0-only
//! Dates (stage plan 4b.3), the twin of niisa_ref/dates.py: a date is a day number, the
//! spreadsheet serial day (days since 30 Dec 1899). Text names a date in ISO form ("2025-11-13")
//! or as day, month in words and year ("13 Nov 2025", "13 November 2025"). All-number forms other
//! than ISO ("11/12/2025") are not dates: day and month order differ by country.

const MONTHS: [&str; 12] = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                            "november", "december"];

pub const SUGGESTION: &str = "Write dates as \"2025-11-13\" or \"13 Nov 2025\"; all-number forms such as 11/12/2025 are refused, as day and month order differ by country.";

fn digits(s: &str, low: usize, high: usize) -> Option<i64> {
    (s.len() >= low && s.len() <= high && s.chars().all(|c| c.is_ascii_digit())).then(|| s.parse().ok()).flatten()
}

fn month(word: &str) -> Option<i64> {
    let w = word.to_lowercase();
    if let Some(i) = MONTHS.iter().position(|m| *m == w) {
        return Some(i as i64 + 1);
    }
    if w.chars().count() == 3 {
        return MONTHS.iter().position(|m| m.starts_with(&w)).map(|i| i as i64 + 1);
    }
    (w == "sept").then_some(9)
}

fn leap(y: i64) -> bool {
    y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
}

fn days_in(y: i64, m: i64) -> i64 {
    [31, if leap(y) { 29 } else { 28 }, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][(m - 1) as usize]
}

/// (year, month, day) of the date the text names, or None (dates.py parse).
pub fn parse(text: &str) -> Option<(i64, i64, i64)> {
    let t = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let (y, m, d) = if let [a, b, c] = t.split('-').collect::<Vec<_>>()[..] {
        (digits(a, 4, 4)?, digits(b, 1, 2)?, digits(c, 1, 2)?)
    } else {
        let parts: Vec<&str> = t.split(' ').collect();
        let [d, w, y] = parts[..] else { return None };
        let w = w.strip_suffix('.').unwrap_or(w);
        if w.is_empty() || !w.chars().all(|c| c.is_ascii_alphabetic()) {
            return None;
        }
        (digits(y, 4, 4)?, month(w)?, digits(d, 1, 2)?)
    };
    ((1..=12).contains(&m) && y >= 1 && d >= 1 && d <= days_in(y, m)).then_some((y, m, d))
}

/// Days from 1 Jan of year 1 (proleptic Gregorian), as Python's date.toordinal.
fn ordinal(y: i64, m: i64, d: i64) -> i64 {
    let py = y - 1;
    let mut n = py * 365 + py / 4 - py / 100 + py / 400;
    for k in 1..m {
        n += days_in(y, k);
    }
    n + d
}

/// The day number of the date the text names, or None.
pub fn serial(text: &str) -> Option<i64> {
    parse(text).map(|(y, m, d)| ordinal(y, m, d) - ordinal(1899, 12, 30))
}

/// The date in ISO form, or None.
pub fn iso(text: &str) -> Option<String> {
    parse(text).map(|(y, m, d)| format!("{y:04}-{m:02}-{d:02}"))
}

/// An all-number date other than ISO (11/12/2025).
pub fn ambiguous(text: &str) -> bool {
    let t = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let parts: Vec<&str> = t.split(['/', '.', '-']).collect();
    let numeric = parts.len() == 3 && digits(parts[0], 1, 4).is_some() && digits(parts[1], 1, 2).is_some() && digits(parts[2], 1, 4).is_some()
        && t.chars().filter(|c| !c.is_ascii_digit()).count() == 2;
    let is_iso = matches!(t.split('-').collect::<Vec<_>>()[..], [a, b, c] if digits(a, 4, 4).is_some() && digits(b, 1, 2).is_some() && digits(c, 1, 2).is_some());
    numeric && !is_iso
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn days_match_spreadsheets() {
        assert_eq!(serial("2025-01-01"), Some(45658));
        assert_eq!(serial("13 Nov 2025"), serial("2025-11-13"));
        assert_eq!(serial("13 november 2025"), serial("2025-11-13"));
        assert_eq!(serial("2025-02-29"), None);
        assert_eq!(serial("11/12/2025"), None);
        assert!(ambiguous("11/12/2025") && !ambiguous("2025-11-12") && !ambiguous("13 Nov 2025"));
        assert_eq!(iso("1 June 2024").as_deref(), Some("2024-06-01"));
    }
}
