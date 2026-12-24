// SPDX-License-Identifier: AGPL-3.0-only
//! HyperLogLog distinct counting, used to size a candidate view before building it.
//!
//! One pass over the leaf store hashes each cell's projected key into 2^P registers. The
//! standard error is about 1.04 / sqrt(2^P), 0.8% at P = 14, whatever the skew of the data,
//! which sample-based estimates cannot promise.

pub const P: u32 = 14;
const M: usize = 1 << P;

#[derive(Clone)]
pub struct Hll {
    regs: Vec<u8>,
}

impl Default for Hll {
    fn default() -> Hll {
        Hll { regs: vec![0; M] }
    }
}

/// A 64-bit mix of a key (two rounds of splitmix64 finalisation over both halves).
#[inline]
fn mix(raw: u128) -> u64 {
    let fold = |mut z: u64| {
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    };
    fold(fold(raw as u64 ^ 0x9E37_79B9_7F4A_7C15) ^ (raw >> 64) as u64)
}

impl Hll {
    #[inline]
    pub fn add(&mut self, raw: u128) {
        let h = mix(raw);
        let idx = (h >> (64 - P)) as usize;
        // Rank of the first set bit in the remaining 64 - P bits (a sentinel bit caps it).
        let rank = ((h << P) | (1 << (P - 1))).leading_zeros() as u8 + 1;
        let r = &mut self.regs[idx];
        if rank > *r {
            *r = rank;
        }
    }

    pub fn merge(mut self, other: Hll) -> Hll {
        for (a, b) in self.regs.iter_mut().zip(other.regs) {
            *a = (*a).max(b);
        }
        self
    }

    /// Estimated distinct count, with linear counting for small sets.
    pub fn count(&self) -> f64 {
        let m = M as f64;
        let (sum, zeros) = self.regs.iter().fold((0.0f64, 0usize), |(s, z), &r| (s + 2f64.powi(-(r as i32)), z + (r == 0) as usize));
        let alpha = 0.7213 / (1.0 + 1.079 / m);
        let raw = alpha * m * m / sum;
        if raw <= 2.5 * m && zeros > 0 {
            m * (m / zeros as f64).ln()
        } else {
            raw
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn count_of(keys: impl Iterator<Item = u128>) -> f64 {
        let mut h = Hll::default();
        keys.for_each(|k| h.add(k));
        h.count()
    }

    #[test]
    fn empty_and_small_sets_are_near_exact() {
        assert_eq!(count_of(std::iter::empty()), 0.0);
        for n in [1u128, 10, 100, 1_000] {
            let c = count_of(0..n);
            assert!((c - n as f64).abs() <= (n as f64 * 0.02).max(1.0), "{n}: {c}");
        }
    }

    #[test]
    fn large_sets_within_three_percent() {
        // Packed-key-like inputs: dense low bits, sparse high bits, and wide keys.
        let cases: Vec<(u128, Box<dyn Fn(u128) -> u128>)> = vec![
            (1_000_000, Box::new(|i| i)),
            (500_000, Box::new(|i| (i % 1000) | ((i / 1000) << 40))),
            (300_000, Box::new(|i| i << 70 | 7)),
        ];
        for (n, f) in cases {
            let c = count_of((0..n).map(&f));
            assert!((c / n as f64 - 1.0).abs() < 0.03, "{n}: {c}");
        }
    }

    #[test]
    fn duplicates_and_skew_do_not_inflate() {
        // 10,000 groups, one holding 90% of a million cells.
        let keys = (0..1_000_000u128).map(|i| if i % 10 != 0 { 0 } else { i % 10_000 });
        let c = count_of(keys);
        assert!((c / 1_000.0 - 1.0).abs() < 0.03, "{c}"); // i % 10 == 0 leaves 1,000 groups
    }

    #[test]
    fn merge_matches_one_pass() {
        let mut a = Hll::default();
        let mut b = Hll::default();
        let mut one = Hll::default();
        for i in 0..200_000u128 {
            if i % 3 == 0 { a.add(i) } else { b.add(i) }
            one.add(i);
        }
        assert_eq!(a.merge(b).count(), one.count());
    }
}
