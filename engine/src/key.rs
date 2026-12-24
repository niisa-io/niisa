// SPDX-License-Identifier: AGPL-3.0-only
//! Cell keys: element IDs packed into one integer, 64 bits where the model allows, else 128.

use std::fmt::Debug;
use std::hash::Hash;

pub struct Packer {
    pub shifts: Vec<u32>,
    pub masks: Vec<u128>,
    pub bits: u32,
}

impl Packer {
    pub fn new(sizes: &[usize]) -> Packer {
        let mut shifts = Vec::new();
        let mut masks = Vec::new();
        let mut at = 0u32;
        for &n in sizes {
            let b = (usize::BITS - (n.max(2) - 1).leading_zeros()).max(1);
            shifts.push(at);
            masks.push((1u128 << b) - 1);
            at += b;
        }
        Packer { shifts, masks, bits: at }
    }
}

pub trait Key: Copy + Eq + Hash + Ord + Send + Sync + Debug + 'static {
    const BITS: u32;
    fn pack(p: &Packer, coord: &[u32]) -> Self;
    fn get(self, p: &Packer, pos: usize) -> u32;
    fn and(self, other: Self) -> Self;
    fn to_u128(self) -> u128;
    fn from_u128(raw: u128) -> Self;
    fn unpack(self, p: &Packer, out: &mut [u32]) {
        for (pos, slot) in out.iter_mut().enumerate().take(p.shifts.len()) {
            *slot = self.get(p, pos);
        }
    }
}

impl Key for u64 {
    const BITS: u32 = 64;
    #[inline]
    fn pack(p: &Packer, coord: &[u32]) -> u64 {
        let mut k = 0u64;
        for (pos, &e) in coord.iter().enumerate() {
            k |= (e as u64) << p.shifts[pos];
        }
        k
    }
    #[inline]
    fn get(self, p: &Packer, pos: usize) -> u32 {
        ((self >> p.shifts[pos]) as u128 & p.masks[pos]) as u32
    }
    #[inline]
    fn and(self, other: u64) -> u64 {
        self & other
    }
    #[inline]
    fn to_u128(self) -> u128 {
        self as u128
    }
    #[inline]
    fn from_u128(raw: u128) -> u64 {
        raw as u64
    }
}

impl Key for u128 {
    const BITS: u32 = 128;
    #[inline]
    fn pack(p: &Packer, coord: &[u32]) -> u128 {
        let mut k = 0u128;
        for (pos, &e) in coord.iter().enumerate() {
            k |= (e as u128) << p.shifts[pos];
        }
        k
    }
    #[inline]
    fn get(self, p: &Packer, pos: usize) -> u32 {
        ((self >> p.shifts[pos]) & p.masks[pos]) as u32
    }
    #[inline]
    fn and(self, other: u128) -> u128 {
        self & other
    }
    #[inline]
    fn to_u128(self) -> u128 {
        self
    }
    #[inline]
    fn from_u128(raw: u128) -> u128 {
        raw
    }
}
