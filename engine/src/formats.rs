// SPDX-License-Identifier: AGPL-3.0-only
//! Display formats (docs/display-formats.md): the format language, checked when a format is
//! saved. niisa_ref/formats.py, word for word.
//!
//! A format is one part, or a positive part and a negative part after `;`. A part holds one
//! number, `0` or `#,##0`, with places after it (`.00`), and may hold `%` once, text in double
//! quotes, `$`, spaces, brackets and signs. Anything else is refused, so a format never fails at
//! display.

pub(crate) const FORMAT_OPTIONS: [&str; 8] = ["0", "#,##0", "0.00", "#,##0.00", "0.0%", "$#,##0", "#,##0 \"FTE\"", "#,##0;(#,##0)"];
pub(crate) const FORMAT_SUGGESTION: &str = "Write a format from these parts: places (0, 0.00), a thousands separator (#,##0), percent (%), text in double \
quotes or a single $, and a negative part after ;. \"\" clears it.";
const MAX_FORMAT: usize = 64;
const MAX_PLACES: usize = 10;
const LITERALS: &str = "$ ()-+";

pub(crate) fn options() -> Vec<String> {
    FORMAT_OPTIONS.iter().map(|s| s.to_string()).collect()
}

/// What is wrong with a format, as a sentence, or None when niisa can show it.
pub(crate) fn format_problem(text: &str) -> Option<String> {
    if text.is_empty() {
        return Some("A format cannot be empty.".into());
    }
    let chars: Vec<char> = text.chars().collect();
    if chars.len() > MAX_FORMAT {
        let head: String = chars[..20].iter().collect();
        return Some(format!("Format '{head}...' is {} characters long; a format is at most {MAX_FORMAT}.", chars.len()));
    }
    let (mut parts, mut start, mut quoted) = (Vec::new(), 0, false);
    for (i, &ch) in chars.iter().enumerate() {
        if ch == '"' {
            quoted = !quoted;
        } else if ch == ';' && !quoted {
            parts.push(&chars[start..i]);
            start = i + 1;
        }
    }
    if quoted {
        return Some(format!("Format '{text}' has a quote that is not closed."));
    }
    parts.push(&chars[start..]);
    if parts.len() > 2 {
        return Some(format!("Format '{text}' has more than two parts: a positive part and, after ;, a negative part."));
    }
    parts.into_iter().find_map(|p| part_problem(text, p))
}

fn part_problem(text: &str, part: &[char]) -> Option<String> {
    if part.iter().all(|c| c.is_whitespace()) {
        return Some(format!("Format '{text}' has an empty part."));
    }
    let bad_number = || Some(format!("Format '{text}' has a number niisa cannot show: write 0 or #,##0, then places such as .00."));
    let (mut numbers, mut percents, mut i) = (0, 0, 0);
    let starts = |i: usize, s: &str| s.chars().enumerate().all(|(k, c)| part.get(i + k) == Some(&c));
    while i < part.len() {
        let ch = part[i];
        if ch == '"' {
            i += part[i + 1..].iter().position(|&c| c == '"').unwrap() + 2;
            continue;
        }
        if ch == '#' || ch == '0' {
            if starts(i, "#,##0") {
                i += 5;
            } else if ch == '0' {
                i += 1;
            } else {
                return bad_number();
            }
            if part.get(i) == Some(&'.') {
                let mut places = 0;
                i += 1;
                while part.get(i) == Some(&'0') {
                    places += 1;
                    i += 1;
                }
                if places == 0 {
                    return Some(format!("Format '{text}' has a '.' with no 0 after it: write the places as .0, .00 and so on."));
                }
                if places > MAX_PLACES {
                    return Some(format!("Format '{text}' has {places} places; a format shows at most {MAX_PLACES}."));
                }
            }
            if part.get(i).is_some_and(|c| "#0.,".contains(*c)) {
                return bad_number();
            }
            numbers += 1;
            continue;
        }
        if ch == '%' {
            percents += 1;
        } else if !LITERALS.contains(ch) {
            return Some(format!("Format '{text}' has '{ch}', which a format cannot hold outside double quotes."));
        }
        i += 1;
    }
    if numbers == 0 {
        return Some(format!("Format '{text}' has a part with no number: write 0 or #,##0 in it."));
    }
    if numbers > 1 {
        return Some(format!("Format '{text}' has more than one number in a part."));
    }
    if percents > 1 {
        return Some(format!("Format '{text}' has more than one % in a part."));
    }
    None
}

#[cfg(test)]
mod tests {
    use super::format_problem;

    #[test]
    fn the_formats_the_design_names_are_taken() {
        for f in ["0", "0.00", "#,##0", "#,##0.00", "0.0%", "$#,##0", "#,##0 \"FTE\"", "#,##0;(#,##0)", "-0.0%", "\"a;b\" 0"] {
            assert_eq!(format_problem(f), None, "{f}");
        }
    }

    #[test]
    fn others_are_refused() {
        for f in ["", "#", "#,#0", "0.", "00", "0,000", "0%%", "0 0", "abc", "0;0;0", "0;", "\"x", "0.00000000000", "0.0E+0"] {
            assert!(format_problem(f).is_some(), "{f}");
        }
    }
}

// ----- display (build step 2; niisa_ref/formats.py display) -----------------------------------

/// Each locale's thousands separator, decimal separator and date form (d, m, y order and the
/// separator). French groups with a narrow no-break space (U+202F), as the CLDR does.
pub(crate) const LOCALES: [(&str, &str, &str, &str, char); 6] = [
    ("en-AU", ",", ".", "dmy", '/'),
    ("en-US", ",", ".", "mdy", '/'),
    ("en-GB", ",", ".", "dmy", '/'),
    ("de-DE", ".", ",", "dmy", '.'),
    ("fr-FR", "\u{202f}", ",", "dmy", '/'),
    ("de-CH", "'", ".", "dmy", '.'),
];
pub(crate) const DEFAULT_LOCALE: &str = "en-US";
const FLOAT_PLACES: usize = 6;

pub(crate) fn locale_names() -> Vec<String> {
    LOCALES.iter().map(|l| l.0.to_string()).collect()
}

fn locale(name: &str) -> &'static (&'static str, &'static str, &'static str, &'static str, char) {
    LOCALES.iter().find(|l| l.0 == name).unwrap_or(&LOCALES[1])
}

/// A number to show: (negative, digits, exponent), value = digits * 10^exponent exactly.
pub(crate) struct Num {
    pub negative: bool,
    pub digits: String,
    pub exp: i64,
}

impl Num {
    /// A fixed value: n / 10^scale.
    pub(crate) fn fixed(n: i128, scale: u32) -> Num {
        Num { negative: n < 0, digits: n.unsigned_abs().to_string(), exp: -(scale as i64) }
    }

    /// A float at its shortest round-trip form (as Python's repr writes it).
    pub(crate) fn float(f: f64) -> Num {
        let s = format!("{:e}", f.abs());
        let (m, e) = s.split_once('e').unwrap_or((&s, "0"));
        let (int, frac) = m.split_once('.').unwrap_or((m, ""));
        let digits = format!("{int}{frac}");
        let digits = digits.trim_start_matches('0');
        Num { negative: f.is_sign_negative() && f != 0.0, digits: if digits.is_empty() { "0".into() } else { digits.to_string() },
              exp: e.parse::<i64>().unwrap_or(0) - frac.len() as i64 }
    }
}

/// digits * 10^exp rounded half away from zero to `places`: the digits of a whole number of
/// 10^-places, no sign.
fn rounded(digits: &str, exp: i64, places: usize) -> String {
    let shift = exp + places as i64;
    if shift >= 0 {
        let s = format!("{digits}{}", "0".repeat(shift as usize));
        let t = s.trim_start_matches('0');
        return if t.is_empty() { "0".into() } else { t.to_string() };
    }
    let at = digits.len() as i64 + shift;
    if at < 0 {
        return "0".into();
    }
    let (keep, cut) = digits.split_at(at as usize);
    let mut whole: Vec<u8> = if keep.is_empty() { vec![b'0'] } else { keep.bytes().collect() };
    if cut.as_bytes().first().is_some_and(|&c| c >= b'5') {
        let mut i = whole.len();
        loop {
            if i == 0 {
                whole.insert(0, b'1');
                break;
            }
            i -= 1;
            if whole[i] == b'9' {
                whole[i] = b'0';
            } else {
                whole[i] += 1;
                break;
            }
        }
    }
    let s = String::from_utf8(whole).unwrap();
    let t = s.trim_start_matches('0');
    if t.is_empty() { "0".into() } else { t.to_string() }
}

fn number_text(whole: &str, places: usize, group: bool, sep: &str, point: &str) -> String {
    let whole = format!("{whole:0>width$}", width = places + 1);
    let (head, tail) = whole.split_at(whole.len() - places);
    let head = if group {
        let b = head.as_bytes();
        let mut chunks = Vec::new();
        let mut i = b.len();
        while i > 0 {
            let s = i.saturating_sub(3);
            chunks.push(&head[s..i]);
            i = s;
        }
        chunks.reverse();
        chunks.join(sep)
    } else {
        head.to_string()
    };
    if places > 0 { format!("{head}{point}{tail}") } else { head }
}

fn split(fmt: &str) -> Vec<String> {
    let (mut parts, mut cur, mut quoted) = (Vec::new(), String::new(), false);
    for ch in fmt.chars() {
        if ch == '"' {
            quoted = !quoted;
        }
        if ch == ';' && !quoted {
            parts.push(std::mem::take(&mut cur));
        } else {
            cur.push(ch);
        }
    }
    parts.push(cur);
    parts
}

/// A part's number: (grouped, places, percent).
fn part_number(part: &[char]) -> (bool, usize, bool) {
    let starts = |i: usize| "#,##0".chars().enumerate().all(|(k, c)| part.get(i + k) == Some(&c));
    let (mut group, mut places, mut percent, mut i, mut seen) = (false, 0, false, 0, false);
    while i < part.len() {
        let ch = part[i];
        if ch == '"' {
            i += part[i + 1..].iter().position(|&c| c == '"').unwrap() + 2;
            continue;
        }
        if ch == '%' {
            percent = true;
        } else if !seen && (starts(i) || ch == '0') {
            group = starts(i);
            seen = true;
            i += if group { 5 } else { 1 };
            if i + 1 < part.len() && part[i] == '.' && part[i + 1] == '0' {
                i += 1;
                while i < part.len() && part[i] == '0' {
                    places += 1;
                    i += 1;
                }
            }
            continue;
        }
        i += 1;
    }
    (group, places, percent)
}

fn render_part(part: &[char], whole: &str, places: usize, group: bool, sep: &str, point: &str) -> String {
    let starts = |i: usize| "#,##0".chars().enumerate().all(|(k, c)| part.get(i + k) == Some(&c));
    let (mut out, mut i, mut done) = (String::new(), 0, false);
    while i < part.len() {
        let ch = part[i];
        if ch == '"' {
            let j = i + 1 + part[i + 1..].iter().position(|&c| c == '"').unwrap();
            out.extend(&part[i + 1..j]);
            i = j + 1;
            continue;
        }
        if !done && (starts(i) || ch == '0') {
            i += if starts(i) { 5 } else { 1 };
            if i + 1 < part.len() && part[i] == '.' && part[i + 1] == '0' {
                i += 1;
                while i < part.len() && part[i] == '0' {
                    i += 1;
                }
            }
            out.push_str(&number_text(whole, places, group, sep, point));
            done = true;
            continue;
        }
        out.push(ch);
        i += 1;
    }
    out
}

/// formats.py display: a number as a format shows it in a locale. fmt None: the default, a
/// thousands separator and the type's places (`scale`; None for float: up to 6 places, trailing
/// zeros dropped). Half away from zero. With a negative part, a negative number shows through it
/// without its sign; with one part, with a leading -. A number that rounds to zero shows unsigned.
pub(crate) fn display(n: &Num, fmt: Option<&str>, scale: Option<u32>, loc: &str) -> String {
    let &(_, sep, point, _, _) = locale(loc);
    let zero = |w: &str| w.bytes().all(|b| b == b'0');
    let Some(fmt) = fmt else {
        let places = scale.map_or(FLOAT_PLACES, |s| s as usize);
        let whole = rounded(&n.digits, n.exp, places);
        let mut text = number_text(&whole, places, true, sep, point);
        if scale.is_none() && places > 0 && text.contains(point) {
            text = text.trim_end_matches('0').trim_end_matches(point).to_string();
        }
        return if n.negative && !zero(&whole) { format!("-{text}") } else { text };
    };
    let parts: Vec<Vec<char>> = split(fmt).iter().map(|p| p.chars().collect()).collect();
    let mut negative = n.negative;
    let mut use_ = if negative && parts.len() == 2 { &parts[1] } else { &parts[0] };
    let (mut group, mut places, mut percent) = part_number(use_);
    let mut whole = rounded(&n.digits, n.exp + if percent { 2 } else { 0 }, places);
    if negative && zero(&whole) {
        use_ = &parts[0];
        negative = false;
        (group, places, percent) = part_number(use_);
        whole = rounded(&n.digits, n.exp + if percent { 2 } else { 0 }, places);
    }
    let text = render_part(use_, &whole, places, group, sep, point);
    if negative && parts.len() == 1 { format!("-{text}") } else { text }
}

/// formats.py display_date: an ISO date (YYYY-MM-DD) in a locale's form; anything else as it is.
pub(crate) fn display_date(iso: &str, loc: &str) -> String {
    let b = iso.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' || !b.iter().enumerate().all(|(i, c)| i == 4 || i == 7 || c.is_ascii_digit()) {
        return iso.to_string();
    }
    let &(_, _, _, order, s) = locale(loc);
    let (y, m, d) = (&iso[..4], &iso[5..7], &iso[8..]);
    match order {
        "mdy" => format!("{m}{s}{d}{s}{y}"),
        _ => format!("{d}{s}{m}{s}{y}"),
    }
}

#[cfg(test)]
mod display_tests {
    use super::*;

    #[test]
    fn as_formats_py_shows() {
        let f = |n: i128, s: u32, fmt: Option<&str>, loc: &str| display(&Num::fixed(n, s), fmt, Some(s), loc);
        assert_eq!(f(1568750075, 2, Some("#,##0"), "en-US"), "15,687,501");
        assert_eq!(f(4106, 4, Some("0.0%"), "de-DE"), "41,1%");
        assert_eq!(f(123450, 2, Some("#,##0.00"), "fr-FR"), "1\u{202f}234,50");
        assert_eq!(f(-123450, 2, Some("#,##0;(#,##0)"), "en-US"), "(1,235)");
        assert_eq!(f(-123450, 2, Some("$#,##0"), "en-US"), "-$1,235");
        assert_eq!(f(-40, 2, Some("0"), "en-US"), "0");
        assert_eq!(f(999995, 3, Some("#,##0.00"), "de-CH"), "1'000.00");
        assert_eq!(f(123450, 2, Some("#,##0 \"FTE\""), "en-US"), "1,235 FTE");
        assert_eq!(f(-123450, 0, None, "en-US"), "-123,450");
        assert_eq!(display(&Num::float(1.0 / 3.0), None, None, "en-US"), "0.333333");
        assert_eq!(display(&Num::float(2.5), None, None, "de-DE"), "2,5");
        assert_eq!(display(&Num::float(1e-7), None, None, "en-US"), "0");
        assert_eq!(display_date("2026-03-04", "en-US"), "03/04/2026");
        assert_eq!(display_date("2026-03-04", "de-CH"), "04.03.2026");
        assert_eq!(display_date("soon", "de-CH"), "soon");
    }
}
