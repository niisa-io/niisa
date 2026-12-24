// SPDX-License-Identifier: AGPL-3.0-only
//! Decimal arithmetic as the Python reference does it: Python's `decimal` at 50 significant
//! digits, rounding half-even (`evaluator.DECIMAL_CONTEXT`). Spreads divide and multiply at this
//! precision before rounding to the cell type, so matching it digit for digit keeps the
//! largest-remainder tie-breaks, and so every spread result, identical to the reference's.

use num_bigint::{BigInt, Sign};
use num_integer::Integer;
use num_traits::{Signed, Zero};
use std::cmp::Ordering;

pub const PREC: usize = 50;

/// A finite decimal: coef x 10^exp. `neg` keeps the sign of a zero (Python prints "-0").
#[derive(Clone, Debug)]
pub struct Dec {
    pub coef: BigInt,
    pub exp: i64,
    pub neg_zero: bool,
}

/// What Python's Decimal(text) gives.
pub enum Parsed {
    Finite(Dec),
    NonFinite,
}

fn pow10(n: u64) -> BigInt {
    num_traits::pow(BigInt::from(10), n as usize)
}

fn digits(x: &BigInt) -> usize {
    if x.is_zero() {
        1
    } else {
        x.abs().to_str_radix(10).len()
    }
}

/// Round |q| + r/den half-even (q, r, den non-negative).
fn round_half_even(q: BigInt, r: &BigInt, den: &BigInt) -> BigInt {
    let twice: BigInt = r * 2u32;
    match twice.cmp(den) {
        Ordering::Greater => q + 1,
        Ordering::Equal if q.is_odd() => q + 1,
        _ => q,
    }
}

impl Dec {
    pub fn zero() -> Dec {
        Dec { coef: BigInt::zero(), exp: 0, neg_zero: false }
    }

    pub fn from_int(n: i64) -> Dec {
        Dec { coef: BigInt::from(n), exp: 0, neg_zero: false }
    }

    /// A scaled integer: n x 10^-scale.
    pub fn scaled(n: i128, scale: u32) -> Dec {
        Dec { coef: BigInt::from(n), exp: -(scale as i64), neg_zero: false }
    }

    /// Decimal(text), Python's syntax: optional sign, digits with an optional point, optional
    /// exponent, surrounding whitespace and underscores between digits allowed; Infinity and
    /// NaN parse as non-finite. None is a syntax error.
    pub fn parse(text: &str) -> Option<Parsed> {
        let t = text.trim();
        let (neg, body) = match t.as_bytes().first() {
            Some(b'-') => (true, &t[1..]),
            Some(b'+') => (false, &t[1..]),
            _ => (false, t),
        };
        let lower = body.to_ascii_lowercase();
        if ["inf", "infinity", "nan", "snan"].contains(&lower.as_str())
            || (lower.starts_with("nan") || lower.starts_with("snan")) && lower.trim_start_matches('s')[3..].chars().all(|c| c.is_ascii_digit())
        {
            return Some(Parsed::NonFinite);
        }
        let clean = |s: &str| -> Option<String> {
            // Underscores only between digits.
            if s.starts_with('_') || s.ends_with('_') || s.contains("__") {
                return None;
            }
            Some(s.replace('_', ""))
        };
        let (mant, exp) = match body.find(['e', 'E']) {
            Some(i) => (&body[..i], Some(&body[i + 1..])),
            None => (body, None),
        };
        let (int_part, frac_part) = match mant.find('.') {
            Some(i) => (&mant[..i], &mant[i + 1..]),
            None => (mant, ""),
        };
        let (int_part, frac_part) = (clean(int_part)?, clean(frac_part)?);
        if int_part.is_empty() && frac_part.is_empty() {
            return None;
        }
        if !int_part.chars().chain(frac_part.chars()).all(|c| c.is_ascii_digit()) {
            return None;
        }
        let mut e: i64 = 0;
        if let Some(x) = exp {
            let x = clean(x)?;
            let (sign, d) = match x.as_bytes().first() {
                Some(b'-') => (-1, &x[1..]),
                Some(b'+') => (1, &x[1..]),
                _ => (1, &x[..]),
            };
            if d.is_empty() || !d.chars().all(|c| c.is_ascii_digit()) {
                return None;
            }
            e = sign * d.parse::<i64>().ok()?;
        }
        let all = format!("{int_part}{frac_part}");
        let mut coef: BigInt = all.parse().ok()?;
        if neg {
            coef = -coef;
        }
        let neg_zero = neg && coef.is_zero();
        Some(Parsed::Finite(Dec { coef, exp: e - frac_part.len() as i64, neg_zero }))
    }

    pub fn is_zero(&self) -> bool {
        self.coef.is_zero()
    }

    /// Round to PREC significant digits, half-even.
    /// The value as Python's decimal holds it after an operation: at most PREC digits, half-even.
    pub fn rounded(mut self) -> Dec {
        let n = digits(&self.coef);
        if n > PREC {
            let drop = (n - PREC) as u64;
            let den = pow10(drop);
            let (q, r) = self.coef.abs().div_rem(&den);
            let mut q = round_half_even(q, &r, &den);
            self.exp += drop as i64;
            if digits(&q) > PREC {
                q /= 10;
                self.exp += 1;
            }
            self.coef = if self.coef.is_negative() { -q } else { q };
        }
        self
    }

    fn aligned(&self, o: &Dec) -> (BigInt, BigInt, i64) {
        let e = self.exp.min(o.exp);
        (&self.coef * pow10((self.exp - e) as u64), &o.coef * pow10((o.exp - e) as u64), e)
    }

    pub fn add(&self, o: &Dec) -> Dec {
        let (a, b, e) = self.aligned(o);
        Dec { coef: a + b, exp: e, neg_zero: false }.rounded()
    }

    pub fn sub(&self, o: &Dec) -> Dec {
        let (a, b, e) = self.aligned(o);
        Dec { coef: a - b, exp: e, neg_zero: false }.rounded()
    }

    pub fn mul(&self, o: &Dec) -> Dec {
        Dec { coef: &self.coef * &o.coef, exp: self.exp + o.exp, neg_zero: false }.rounded()
    }

    pub fn mul_int(&self, k: i64) -> Dec {
        self.mul(&Dec::from_int(k))
    }

    /// self / o to PREC significant digits, half-even. Panics on division by zero (callers check).
    pub fn div(&self, o: &Dec) -> Dec {
        assert!(!o.is_zero(), "decimal division by zero");
        if self.is_zero() {
            return Dec { coef: BigInt::zero(), exp: self.exp - o.exp, neg_zero: false };
        }
        let negative = self.coef.is_negative() != o.coef.is_negative();
        let (a, b) = (self.coef.abs(), o.coef.abs());
        let (la, lb) = (digits(&a) as i64, digits(&b) as i64);
        // k = floor(log10(a / b))
        let mut k = la - lb;
        let below = if k >= 0 { a < &b * pow10(k as u64) } else { &a * pow10((-k) as u64) < b };
        if below {
            k -= 1;
        }
        let shift = PREC as i64 - 1 - k;
        let (num, den) = if shift >= 0 { (&a * pow10(shift as u64), b) } else { (a, &b * pow10((-shift) as u64)) };
        let (q, r) = num.div_rem(&den);
        let ideal = self.exp - o.exp;
        let mut exp = ideal - shift;
        let mut q = if r.is_zero() {
            // Exact: as close to the ideal exponent as trailing zeros allow.
            let mut q = q;
            let ten = BigInt::from(10);
            while exp < ideal && (&q % &ten).is_zero() {
                q /= 10;
                exp += 1;
            }
            q
        } else {
            round_half_even(q, &r, &den)
        };
        if digits(&q) > PREC {
            q /= 10;
            exp += 1;
        }
        Dec { coef: if negative { -q } else { q }, exp, neg_zero: false }
    }

    /// to_integral_value(ROUND_FLOOR): unchanged when already whole (keeping its exponent).
    pub fn floor_dec(&self) -> Dec {
        if self.exp >= 0 {
            return self.clone();
        }
        Dec { coef: self.floor(), exp: 0, neg_zero: false }
    }

    /// Plain notation (no exponent), for the engine's parser.
    pub fn plain(&self) -> String {
        let digits_str = self.coef.abs().to_str_radix(10);
        let sign = if self.coef.is_negative() { "-" } else { "" };
        if self.exp >= 0 {
            return format!("{sign}{digits_str}{}", "0".repeat(self.exp as usize));
        }
        let s = (-self.exp) as usize;
        let padded = if digits_str.len() <= s { format!("{}{}", "0".repeat(s + 1 - digits_str.len()), digits_str) } else { digits_str };
        let (a, b) = padded.split_at(padded.len() - s);
        format!("{sign}{a}.{b}")
    }

    pub fn cmp_value(&self, o: &Dec) -> Ordering {
        let (a, b, _) = self.aligned(o);
        a.cmp(&b)
    }

    pub fn eq_value(&self, o: &Dec) -> bool {
        self.cmp_value(o) == Ordering::Equal
    }

    /// eq_value(&Dec::scaled(n, scale)) without building it: a value at that scale (the usual
    /// case when a load compares old and new cells) compares its coefficient.
    pub fn eq_scaled(&self, n: i128, scale: u32) -> bool {
        if self.exp == -(scale as i64) {
            if let Some(c) = num_traits::ToPrimitive::to_i128(&self.coef) {
                return c == n;
            }
        }
        self.eq_value(&Dec::scaled(n, scale))
    }

    /// Python's Decimal.adjusted(): the exponent of the most significant digit.
    pub fn adjusted(&self) -> i64 {
        self.exp + digits(&self.coef) as i64 - 1
    }

    /// The value as an i64 when it is whole and within ±limit.
    pub fn whole(&self, limit: i64) -> Option<i64> {
        if !self.fits_scale(0) {
            return None;
        }
        let v = self.floor();
        if v.abs() > BigInt::from(limit) {
            return None;
        }
        v.to_string().parse().ok()
    }

    /// quantize(Decimal(1).scaleb(e), ROUND_HALF_EVEN): rounded half-even to exponent e.
    pub fn quantize_exp(&self, e: i64) -> Dec {
        let shift = self.exp - e;
        let coef = if shift >= 0 {
            &self.coef * pow10(shift as u64)
        } else {
            let den = pow10((-shift) as u64);
            let (q, r) = self.coef.abs().div_rem(&den);
            let q = round_half_even(q, &r, &den);
            if self.coef.is_negative() { -q } else { q }
        };
        Dec { coef, exp: e, neg_zero: false }
    }

    /// self ^ n exactly (n > 0), before rounding.
    pub fn pow_exact(&self, n: u32) -> Dec {
        Dec { coef: num_traits::pow(self.coef.clone(), n as usize), exp: self.exp * n as i64, neg_zero: false }
    }

    pub fn abs(&self) -> Dec {
        Dec { coef: self.coef.abs(), exp: self.exp, neg_zero: false }
    }

    /// The value rounded half-even to `scale` decimals, as a scaled integer (quantize).
    pub fn quantize(&self, scale: u32) -> BigInt {
        let shift = self.exp + scale as i64;
        if shift >= 0 {
            &self.coef * pow10(shift as u64)
        } else {
            let den = pow10((-shift) as u64);
            let (q, r) = self.coef.abs().div_rem(&den);
            let q = round_half_even(q, &r, &den);
            if self.coef.is_negative() {
                -q
            } else {
                q
            }
        }
    }

    /// Does the value have no more than `scale` decimals?
    pub fn fits_scale(&self, scale: u32) -> bool {
        self.eq_value(&Dec { coef: self.quantize(scale), exp: -(scale as i64), neg_zero: false })
    }

    pub fn floor(&self) -> BigInt {
        if self.exp >= 0 {
            return &self.coef * pow10(self.exp as u64);
        }
        self.coef.div_floor(&pow10((-self.exp) as u64))
    }

    pub fn from_big(n: BigInt, scale: u32) -> Dec {
        Dec { coef: n, exp: -(scale as i64), neg_zero: false }
    }

    /// Python's str(Decimal).
    pub fn to_py_string(&self) -> String {
        let digits_str = self.coef.abs().to_str_radix(10);
        let sign = if self.coef.sign() == Sign::Minus || self.neg_zero { "-" } else { "" };
        let n = digits_str.len() as i64;
        let leftdigits = self.exp + n;
        let dotplace = if self.exp <= 0 && leftdigits > -6 { leftdigits } else { 1 };
        let (intpart, fracpart) = if dotplace <= 0 {
            ("0".to_string(), format!(".{}{}", "0".repeat((-dotplace) as usize), digits_str))
        } else if dotplace >= n {
            (format!("{}{}", digits_str, "0".repeat((dotplace - n) as usize)), String::new())
        } else {
            (digits_str[..dotplace as usize].to_string(), format!(".{}", &digits_str[dotplace as usize..]))
        };
        let exp = if leftdigits == dotplace { String::new() } else { format!("E{:+}", leftdigits - dotplace) };
        format!("{sign}{intpart}{fracpart}{exp}")
    }
}

impl PartialEq for Dec {
    fn eq(&self, o: &Dec) -> bool {
        self.eq_value(o)
    }
}

/// Python's str() of a JSON number as json.loads gives it: ints as they are, floats as repr.
pub fn py_number_str(n: &serde_json::Number) -> String {
    if let Some(i) = n.as_i64() {
        return i.to_string();
    }
    if let Some(u) = n.as_u64() {
        return u.to_string();
    }
    py_float_repr(n.as_f64().unwrap_or(0.0))
}

/// Python's repr(float): shortest round-trip digits, scientific below 1e-4 and from 1e16.
pub fn py_float_repr(f: f64) -> String {
    if f.is_nan() {
        return "nan".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { "inf".into() } else { "-inf".into() };
    }
    if f == 0.0 {
        return if f.is_sign_negative() { "-0.0".into() } else { "0.0".into() };
    }
    // Rust's {:e} gives the shortest round-trip digits as d.ddde<exp>.
    let s = format!("{:e}", f);
    let (mant, exp) = s.split_once('e').unwrap();
    let exp: i32 = exp.parse().unwrap();
    let neg = mant.starts_with('-');
    let digits: String = mant.chars().filter(|c| c.is_ascii_digit()).collect();
    let sign = if neg { "-" } else { "" };
    if !(-4..16).contains(&exp) {
        let (h, t) = digits.split_at(1);
        let m = if t.is_empty() { h.to_string() } else { format!("{h}.{t}") };
        return format!("{sign}{m}e{}{:02}", if exp < 0 { "-" } else { "+" }, exp.abs());
    }
    let point = exp + 1; // digits before the point
    if point <= 0 {
        format!("{sign}0.{}{}", "0".repeat((-point) as usize), digits)
    } else if point as usize >= digits.len() {
        format!("{sign}{}{}.0", digits, "0".repeat(point as usize - digits.len()))
    } else {
        let (a, b) = digits.split_at(point as usize);
        format!("{sign}{a}.{b}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(s: &str) -> Dec {
        match Dec::parse(s) {
            Some(Parsed::Finite(x)) => x,
            _ => panic!("{s}"),
        }
    }

    #[test]
    fn strings_follow_python() {
        // Expected values from Python's str(Decimal(text)).
        for (input, want) in [("100", "100"), ("1.50", "1.50"), ("1e2", "1E+2"), ("-0", "-0"), (" 0.0000001 ", "1E-7"),
                              ("0.000001", "0.000001"), ("1_000.5", "1000.5"), ("12E-3", "0.012"), (".5", "0.5"), ("5.", "5")] {
            assert_eq!(d(input).to_py_string(), want, "{input}");
        }
        assert!(Dec::parse("abc").is_none());
        assert!(Dec::parse("1__0").is_none());
        assert!(matches!(Dec::parse("Infinity"), Some(Parsed::NonFinite)));
    }

    #[test]
    fn arithmetic_follows_python_at_50_digits() {
        // Expected values from Python with Context(prec=50, rounding=ROUND_HALF_EVEN).
        assert_eq!(d("1").div(&d("3")).to_py_string(), "0.33333333333333333333333333333333333333333333333333");
        assert_eq!(d("2").div(&d("3")).to_py_string(), "0.66666666666666666666666666666666666666666666666667");
        assert_eq!(d("1234.5").div(&d("7")).mul(&d("100.00")).to_py_string(), "17635.714285714285714285714285714285714285714285714");
        assert!(d("10").div(&d("4")).eq_value(&d("2.5")));
        assert_eq!(d("-7").div(&d("2")).floor(), BigInt::from(-4));
        assert_eq!(d("2.675").quantize(2), BigInt::from(268));
        assert_eq!(d("2.665").quantize(2), BigInt::from(266));
        assert!(!d("1.005").fits_scale(2));
        assert!(d("1.000").fits_scale(2));
        // Exponents as Python tracks them.
        let units = d("-3").div(&d("0.1"));
        assert_eq!(units.to_py_string(), "-3E+1");
        assert_eq!(units.floor_dec().mul(&d("0.1")).to_py_string(), "-3");
        assert_eq!(d("-30.5").div(&d("0.1")).floor_dec().to_py_string(), "-305");
        assert_eq!(d("7").div(&d("0.01")).to_py_string(), "7E+2");
        assert_eq!(d("1.20").div(&d("0.4")).to_py_string(), "3.0");
        assert_eq!(d("0").div(&d("0.4")).to_py_string(), "0E+1");
        assert_eq!(d("9.99999999999999999999999999999999999999999999999999").mul(&d("1")).to_py_string(),
                   "10.000000000000000000000000000000000000000000000000");
        assert_eq!(d("-3E+1").plain(), "-30");
        assert_eq!(d("0.05").plain(), "0.05");
    }

    #[test]
    fn float_repr_follows_python() {
        for (f, want) in [(100.5, "100.5"), (1e16, "1e+16"), (1e15, "1000000000000000.0"), (0.0001, "0.0001"),
                          (0.00001, "1e-05"), (-2.5, "-2.5"), (0.1 + 0.2, "0.30000000000000004"), (123456789.0, "123456789.0")] {
            assert_eq!(py_float_repr(f), want, "{f}");
        }
    }
}
