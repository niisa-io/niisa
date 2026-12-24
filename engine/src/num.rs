// SPDX-License-Identifier: AGPL-3.0-only
//! Exact arithmetic for rule evaluation.
//!
//! Stored values are fixed-point integers at a cube-wide scale. Rule expressions are evaluated on
//! exact rationals and rounded half-even to the target cell's scale, which reproduces the
//! reference evaluator's results exactly, including ties such as 500.165 -> 500.16.

use std::fmt;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Q {
    pub n: i128,
    pub d: i128,
}

pub fn pow10(scale: u32) -> i128 {
    10i128.pow(scale)
}

fn gcd(mut a: i128, mut b: i128) -> i128 {
    a = a.abs();
    b = b.abs();
    while b != 0 {
        let t = a % b;
        a = b;
        b = t;
    }
    a
}

fn ck(v: Option<i128>) -> i128 {
    v.expect("rational overflow in rule evaluation")
}

impl Q {
    pub const ZERO: Q = Q { n: 0, d: 1 };

    pub fn new(n: i128, d: i128) -> Q {
        assert!(d != 0, "zero denominator");
        let (mut n, mut d) = if d < 0 { (-n, -d) } else { (n, d) };
        let g = gcd(n, d);
        if g > 1 {
            n /= g;
            d /= g;
        }
        Q { n, d }
    }

    pub fn scaled(v: i128, scale: u32) -> Q {
        Q::new(v, pow10(scale))
    }

    pub fn is_zero(self) -> bool {
        self.n == 0
    }

    pub fn neg(self) -> Q {
        Q { n: -self.n, d: self.d }
    }

    pub fn cmp_q(self, o: Q) -> std::cmp::Ordering {
        ck(self.n.checked_mul(o.d)).cmp(&ck(o.n.checked_mul(self.d)))
    }

    /// Round half-even to `scale` decimals, returning the scaled integer.
    pub fn round_scaled(self, scale: u32) -> i128 {
        let num = ck(self.n.checked_mul(pow10(scale)));
        let q = num.div_euclid(self.d);
        let r = num.rem_euclid(self.d);
        let twice = r * 2;
        if twice > self.d || (twice == self.d && q % 2 != 0) {
            q + 1
        } else {
            q
        }
    }

    // Checked arithmetic for rule evaluation: None when a numerator or denominator would
    // outgrow 128 bits (the engine then evaluates the rule in 50-digit decimal instead).
    pub fn try_add(self, o: Q) -> Option<Q> {
        let g = gcd(self.d, o.d);
        let l = (self.d / g).checked_mul(o.d)?;
        let a = self.n.checked_mul(l / self.d)?;
        let b = o.n.checked_mul(l / o.d)?;
        Some(Q::new(a.checked_add(b)?, l))
    }

    pub fn try_sub(self, o: Q) -> Option<Q> {
        self.try_add(o.neg())
    }

    pub fn try_mul(self, o: Q) -> Option<Q> {
        let g1 = gcd(self.n, o.d).max(1);
        let g2 = gcd(o.n, self.d).max(1);
        let n = (self.n / g1).checked_mul(o.n / g2)?;
        let d = (self.d / g2).checked_mul(o.d / g1)?;
        Some(Q::new(n, d))
    }

    pub fn try_div(self, o: Q) -> Option<Q> {
        self.try_mul(Q::new(o.d, o.n))
    }

    pub fn try_cmp(self, o: Q) -> Option<std::cmp::Ordering> {
        Some(self.n.checked_mul(o.d)?.cmp(&o.n.checked_mul(self.d)?))
    }

    pub fn try_round_scaled(self, scale: u32) -> Option<i128> {
        self.n.checked_mul(pow10(scale))?;
        Some(self.round_scaled(scale))
    }

    pub fn to_f64(self) -> f64 {
        self.n as f64 / self.d as f64
    }
}

/// Parse a decimal string into an integer scaled to `scale`, rejecting extra decimals.
pub fn parse_scaled(text: &str, scale: u32) -> Result<i128, String> {
    let t = text.trim();
    let (neg, body) = match t.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, t),
    };
    let (int_part, frac_part) = match body.split_once('.') {
        Some((a, b)) => (a, b),
        None => (body, ""),
    };
    let frac_trimmed = frac_part.trim_end_matches('0');
    if frac_trimmed.len() as u32 > scale {
        return Err(format!("value {} has more than {} decimal places", text, scale));
    }
    let int_val: i128 = if int_part.is_empty() { 0 } else { int_part.parse().map_err(|_| format!("bad number {}", text))? };
    let mut frac_val: i128 = 0;
    for (i, ch) in frac_trimmed.chars().enumerate() {
        let digit = ch.to_digit(10).ok_or(format!("bad number {}", text))? as i128;
        frac_val += digit * pow10(scale - 1 - i as u32);
    }
    let v = int_val * pow10(scale) + frac_val;
    Ok(if neg { -v } else { v })
}

pub struct Fixed(pub i128, pub u32);

impl fmt::Display for Fixed {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (v, s) = (self.0, self.1);
        if s == 0 {
            return write!(f, "{}", v);
        }
        let p = pow10(s);
        let sign = if v < 0 { "-" } else { "" };
        let a = v.abs();
        write!(f, "{}{}.{:0width$}", sign, a / p, a % p, width = s as usize)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn half_even() {
        assert_eq!(Q::new(500165, 1000).round_scaled(2), 50016);
        assert_eq!(Q::new(500175, 1000).round_scaled(2), 50018);
        assert_eq!(Q::new(-500165, 1000).round_scaled(2), -50016);
        assert_eq!(Q::new(1, 3).round_scaled(2), 33);
        assert_eq!(Q::new(-2, 3).round_scaled(2), -67);
    }

    #[test]
    fn parse_and_format() {
        assert_eq!(parse_scaled("12.5", 2).unwrap(), 1250);
        assert_eq!(parse_scaled("-0.05", 2).unwrap(), -5);
        assert!(parse_scaled("1.234", 2).is_err());
        assert_eq!(Fixed(-5, 2).to_string(), "-0.05");
        assert_eq!(Fixed(60, 1).to_string(), "6.0");
    }
}
