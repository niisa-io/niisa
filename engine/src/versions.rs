// SPDX-License-Identifier: AGPL-3.0-only
//! Shared version history (docs/swarm-design.md, step 1): what a cell held at a pinned version of
//! the base, kept once however many readers share the version. While a version is pinned, the
//! first change to each cell after it saves the value it replaces; with no pin nothing is saved.
//!
//! A step holds the old values of the cells changed between its version and the next pinned one,
//! so a read passes at most as many steps as there are pinned versions after its own.

use crate::key::Key;
use rustc_hash::FxHashMap;
use std::collections::BTreeMap;

type Text = (usize, Vec<u32>);

struct Step<K> {
    /// Per cube: what each changed cell held (None: no cell) at the step's version.
    cells: Vec<FxHashMap<K, Option<i64>>>,
    texts: FxHashMap<Text, Option<u32>>,
}

/// What became of a pinned version on `release`.
#[derive(Debug, PartialEq, Eq)]
pub enum Release {
    NotPinned,
    /// Others still hold it.
    Held,
    /// Its step went, into this pinned version if there was one before it.
    Gone(Option<u64>),
}

/// What differs from the base at a version: cells per cube, and texts.
pub type Differences<K> = (Vec<FxHashMap<K, Option<i64>>>, FxHashMap<Text, Option<u32>>);

pub struct Versions<K> {
    cubes: usize,
    /// Pinned version -> how many hold it, and its step.
    pins: BTreeMap<u64, (usize, Step<K>)>,
    /// Per cube: each cell some step holds -> (step's version, old value), oldest first. So a
    /// read at a version finds a cell's old value in one lookup, however many versions are pinned.
    index: Vec<FxHashMap<K, Vec<(u64, Option<i64>)>>>,
    last: u64,
    /// Whether the base changed since the last version was numbered.
    moved: bool,
}

impl<K: Key> Versions<K> {
    pub fn new(cubes: usize) -> Versions<K> {
        Versions { cubes, pins: BTreeMap::new(), index: vec![FxHashMap::default(); cubes], last: 0, moved: true }
    }

    fn step(&self) -> Step<K> {
        Step { cells: vec![FxHashMap::default(); self.cubes], texts: FxHashMap::default() }
    }

    /// The version `pin` would give now (a sandbox opened beside other calls, pinned later).
    pub fn next_pin(&self) -> u64 {
        if self.moved || !self.pins.contains_key(&self.last) { self.last + 1 } else { self.last }
    }

    /// Keep the base as it is now readable; pins taken with no change between share a version.
    pub fn pin(&mut self) -> u64 {
        if self.moved || !self.pins.contains_key(&self.last) {
            self.last += 1;
            self.moved = false;
        }
        let empty = self.step();
        self.pins.entry(self.last).or_insert((0, empty)).0 += 1;
        self.last
    }

    /// Let a pin go. With the version's last one, its step goes, into the pinned version before
    /// it if there is one: that one's own older values win.
    #[cfg(test)]
    pub fn unpin(&mut self, version: u64) -> bool {
        self.release(version) != Release::NotPinned
    }

    /// `unpin`, saying what became of the version's step.
    pub fn release(&mut self, version: u64) -> Release {
        let Some(p) = self.pins.get_mut(&version) else { return Release::NotPinned };
        p.0 -= 1;
        if p.0 > 0 {
            return Release::Held;
        }
        let (_, gone) = self.pins.remove(&version).unwrap();
        let into = self.pins.range(..version).next_back().map(|(v, _)| *v);
        let before = into.map(|v| &mut self.pins.get_mut(&v).unwrap().1);
        match before {
            Some(before) => {
                for (cube, (to, from)) in before.cells.iter_mut().zip(gone.cells).enumerate() {
                    for (k, v) in from {
                        let at = self.index[cube].get_mut(&k).expect("a step's cell is indexed");
                        let i = at.iter().position(|x| x.0 == version).expect("indexed at its step");
                        if to.contains_key(&k) {
                            at.remove(i); // the older value stays
                        } else {
                            to.insert(k, v);
                            at[i].0 = into.unwrap();
                        }
                    }
                }
                for (k, v) in gone.texts {
                    before.texts.entry(k).or_insert(v);
                }
            }
            None => {
                for (cube, from) in gone.cells.into_iter().enumerate() {
                    for (k, _) in from {
                        let at = self.index[cube].get_mut(&k).expect("a step's cell is indexed");
                        at.retain(|x| x.0 != version);
                        if at.is_empty() {
                            self.index[cube].remove(&k);
                        }
                    }
                }
            }
        }
        Release::Gone(into)
    }

    /// Whether a version is pinned.
    pub fn is_pinned(&self, version: u64) -> bool {
        self.pins.contains_key(&version)
    }

    /// Whether a text of one of `cubes` changed since a pinned version (incremental links: a link
    /// mapping an attribute reads its text).
    pub fn texts_changed_since(&self, version: u64, cubes: &[usize]) -> bool {
        self.pins.range(version..).any(|(_, p)| p.1.texts.keys().any(|(c, _)| cubes.contains(c)))
    }

    /// Pinned versions, oldest first.
    pub fn pinned(&self) -> Vec<u64> {
        self.pins.keys().copied().collect()
    }

    /// What a cell held at a pinned version, if it has changed since (None: unchanged since).
    #[inline]
    pub fn old_at(&self, version: u64, cube: usize, k: &K) -> Option<Option<i64>> {
        let at = self.index[cube].get(k)?;
        at.iter().find(|x| x.0 >= version).map(|x| x.1)
    }

    /// Dec 11: the latest pinned version a change of the cube is kept under (None: none kept). A
    /// cube is unchanged since a pinned version `v` when this is None or below `v`.
    pub fn latest_change(&self, cube: usize) -> Option<u64> {
        self.index.get(cube)?.values().flat_map(|at| at.iter().map(|x| x.0)).max()
    }

    /// Whether any cell of a cube has changed since some pinned version.
    #[inline]
    pub fn any_changed(&self, cube: usize) -> bool {
        !self.index[cube].is_empty()
    }

    /// The cells of a cube changed since a pinned version, with what they held at it.
    pub fn changed_since(&self, version: u64, cube: usize) -> impl Iterator<Item = (K, Option<i64>)> + '_ {
        self.index[cube].iter().filter_map(move |(k, at)| at.iter().find(|x| x.0 >= version).map(|x| (*k, x.1)))
    }

    /// The cells a pinned version's own step holds (changed between it and the next pinned one),
    /// with what they held at it.
    pub fn step_cells(&self, version: u64, cube: usize) -> impl Iterator<Item = (K, Option<i64>)> + '_ {
        self.pins.get(&version).into_iter().flat_map(move |p| p.1.cells[cube].iter().map(|(k, v)| (*k, *v)))
    }

    /// The base is about to change a cell that holds `old`, or has just done so.
    #[inline]
    pub fn record(&mut self, cube: usize, k: K, old: Option<i64>) {
        self.moved = true;
        if let Some(mut p) = self.pins.last_entry() {
            let version = *p.key();
            if let std::collections::hash_map::Entry::Vacant(e) = p.get_mut().1.cells[cube].entry(k) {
                e.insert(old);
                self.index[cube].entry(k).or_default().push((version, old));
            }
        }
    }

    /// `record` for many cells of one cube, in order (a commit folding millions, Dec 4): the newest
    /// step takes each cell it does not hold yet, then the index takes those, each map grown once.
    pub fn record_many(&mut self, cube: usize, cells: &[(K, Option<i64>)]) {
        if cells.is_empty() {
            return;
        }
        self.moved = true;
        let Some(mut p) = self.pins.last_entry() else { return };
        let version = *p.key();
        let step = &mut p.get_mut().1.cells[cube];
        step.reserve(cells.len());
        let mut fresh: Vec<(K, Option<i64>)> = Vec::with_capacity(cells.len());
        for &(k, old) in cells {
            if let std::collections::hash_map::Entry::Vacant(e) = step.entry(k) {
                e.insert(old);
                fresh.push((k, old));
            }
        }
        let index = &mut self.index[cube];
        index.reserve(fresh.len());
        for (k, old) in fresh {
            index.entry(k).or_default().push((version, old));
        }
    }

    pub fn record_text(&mut self, cube: usize, coord: &[u32], old: Option<u32>) {
        self.moved = true;
        if let Some(mut p) = self.pins.last_entry() {
            p.get_mut().1.texts.entry((cube, coord.to_vec())).or_insert(old);
        }
    }

    /// The cells and texts changed since a pinned version, as they were at it: the oldest step's
    /// value wins. None: the version is not pinned.
    pub fn since(&self, version: u64) -> Option<Differences<K>> {
        if !self.pins.contains_key(&version) {
            return None;
        }
        let Step { mut cells, mut texts } = self.step();
        for (_, s) in self.pins.range(version..).map(|(_, p)| p) {
            for (to, from) in cells.iter_mut().zip(&s.cells) {
                for (k, v) in from {
                    to.entry(*k).or_insert(*v);
                }
            }
            for (k, v) in &s.texts {
                texts.entry(k.clone()).or_insert(*v);
            }
        }
        Some((cells, texts))
    }

    /// Pinned versions, and old values kept for them.
    pub fn size(&self) -> (usize, usize) {
        (self.pins.len(), self.pins.values().map(|(_, s)| s.cells.iter().map(|c| c.len()).sum::<usize>() + s.texts.len()).sum())
    }

    /// The same history under other keys (Engine::widen).
    pub fn rekey<K2: Key>(self, f: impl Fn(&K) -> K2) -> Versions<K2> {
        let pins = self.pins.into_iter().map(|(v, (n, s))| {
            let cells = s.cells.into_iter().map(|c| c.iter().map(|(k, x)| (f(k), *x)).collect()).collect();
            (v, (n, Step { cells, texts: s.texts }))
        });
        let pins: BTreeMap<u64, (usize, Step<K2>)> = pins.collect();
        let mut index: Vec<FxHashMap<K2, Vec<(u64, Option<i64>)>>> = vec![FxHashMap::default(); self.cubes];
        for (v, (_, s)) in &pins {
            for (cube, cells) in s.cells.iter().enumerate() {
                for (k, x) in cells {
                    index[cube].entry(*k).or_default().push((*v, *x));
                }
            }
        }
        Versions { cubes: self.cubes, pins, index, last: self.last, moved: self.moved }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn at(v: &Versions<u64>, version: u64) -> Vec<(u64, Option<i64>)> {
        let mut x: Vec<_> = v.since(version).unwrap().0.remove(0).into_iter().collect();
        x.sort();
        x
    }

    #[test]
    fn nothing_is_kept_without_a_pin() {
        let mut v: Versions<u64> = Versions::new(1);
        v.record(0, 7, Some(1));
        v.record_text(0, &[1], None);
        assert_eq!(v.size(), (0, 0));
        let p = v.pin();
        assert_eq!(at(&v, p), []);
        v.record(0, 7, Some(2));
        assert!(v.unpin(p) && !v.unpin(p));
        assert_eq!(v.size(), (0, 0));
        assert!(v.since(p).is_none());
        assert_ne!(v.pin(), p, "a version that is gone is not named again");
    }

    #[test]
    fn a_shared_version_is_kept_once() {
        let mut v: Versions<u64> = Versions::new(1);
        let p = v.pin();
        assert!((0..999).all(|_| v.pin() == p));
        for old in 0..50 {
            v.record(0, 1, Some(old));
        }
        assert_eq!((v.size(), at(&v, p)), ((1, 1), vec![(1, Some(0))]));
        for _ in 0..999 {
            v.unpin(p);
        }
        assert_eq!(at(&v, p), [(1, Some(0))]);
        v.unpin(p);
        assert_eq!(v.size(), (0, 0));
    }

    #[test]
    fn each_version_sees_its_own_past() {
        let mut v: Versions<u64> = Versions::new(1);
        let a = v.pin();
        v.record(0, 1, None); // 1: none -> 10
        let b = v.pin();
        v.record(0, 1, Some(10)); // -> 20
        v.record(0, 2, Some(5));
        let c = v.pin();
        v.record(0, 2, Some(6));
        assert!(a < b && b < c);
        assert_eq!(at(&v, a), [(1, None), (2, Some(5))]);
        assert_eq!(at(&v, b), [(1, Some(10)), (2, Some(5))]);
        assert_eq!(at(&v, c), [(2, Some(6))]);
        v.unpin(b); // the middle one goes: the others see what they saw
        assert_eq!(at(&v, a), [(1, None), (2, Some(5))]);
        assert_eq!(at(&v, c), [(2, Some(6))]);
        v.unpin(a);
        assert_eq!((at(&v, c), v.size()), (vec![(2, Some(6))], (1, 1)));
    }

    /// Every cell's old value through the index agrees with `since`, at every pinned version.
    fn index_agrees(v: &Versions<u64>) {
        for p in v.pinned() {
            let mut a: Vec<_> = v.changed_since(p, 0).collect();
            a.sort();
            assert_eq!(a, at(v, p), "at version {p}");
            for (k, x) in &a {
                assert_eq!(v.old_at(p, 0, k), Some(*x));
            }
        }
        if v.pinned().is_empty() {
            assert!(!v.any_changed(0));
        }
    }

    #[test]
    fn the_index_follows_pins_and_merges() {
        // A fixed pseudo-random run of pins, changes and unpins.
        let mut v: Versions<u64> = Versions::new(1);
        let mut held: Vec<u64> = Vec::new();
        let mut value = [0i64; 8];
        let mut seed = 7u64;
        let mut next = || {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            (seed >> 33) as usize
        };
        for _ in 0..3000 {
            match next() % 4 {
                0 => held.push(v.pin()),
                1 if !held.is_empty() => {
                    let i = next() % held.len();
                    let gone = held.swap_remove(i);
                    assert!(v.unpin(gone));
                }
                _ => {
                    let k = next() % 8;
                    let old = if value[k] == 0 { None } else { Some(value[k]) };
                    v.record(0, k as u64, old);
                    value[k] = (next() % 5) as i64;
                }
            }
            index_agrees(&v);
        }
        for p in held.drain(..) {
            v.unpin(p);
        }
        index_agrees(&v);
        assert_eq!(v.size(), (0, 0));
    }

    #[test]
    fn text_follows_the_same_rules() {
        let mut v: Versions<u64> = Versions::new(1);
        let a = v.pin();
        v.record_text(0, &[3], Some(1));
        let b = v.pin();
        v.record_text(0, &[3], Some(2));
        let text = |v: &Versions<u64>, p| v.since(p).unwrap().1[&(0, vec![3])];
        assert_eq!((text(&v, a), text(&v, b)), (Some(1), Some(2)));
        v.unpin(b);
        assert_eq!(text(&v, a), Some(1));
    }
}
