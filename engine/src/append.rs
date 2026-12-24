// SPDX-License-Identifier: AGPL-3.0-only
//! Containers a plain `create_sandbox` can add to with the model held shared
//! (docs/create-sandbox-alongside.md): everything else about them is as a `Vec` or a map.
//!
//! `AppendList` is a list that grows through `&self`: its items live in chunks that are never
//! moved, so a reference to an item stays good while others are added. Taking items out needs
//! `&mut self` (the model held alone), as with a `Vec`.
//!
//! `OvMap` is the map of a model's sandbox overlays by id: overlays added through `&self` wait in
//! a list of their own (`fresh`) until the model is next held alone, when they move into the map
//! (`settle`). Lookups see both. Its `&mut` methods refuse to run while any wait: whoever holds
//! the model alone settles them first (for the engine's overlays that also pins their version).

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Mutex, OnceLock};

/// Chunk `c` holds `FIRST << c` items; 40 chunks hold more than any count of sandboxes.
const FIRST: usize = 16;
const CHUNKS: usize = 40;

fn locate(i: usize) -> (usize, usize) {
    // Chunk c starts at FIRST * (2^c - 1).
    let c = (usize::BITS - 1 - (i / FIRST + 1).leading_zeros()) as usize;
    (c, i - FIRST * ((1 << c) - 1))
}

pub struct AppendList<T> {
    chunks: [OnceLock<Box<[OnceLock<T>]>>; CHUNKS],
    len: AtomicUsize,
    /// One add at a time (adds are rare and short; reads never take it).
    adding: Mutex<()>,
}

impl<T> Default for AppendList<T> {
    fn default() -> Self {
        AppendList { chunks: std::array::from_fn(|_| OnceLock::new()), len: AtomicUsize::new(0), adding: Mutex::new(()) }
    }
}

impl<T> AppendList<T> {
    pub fn new() -> Self {
        Self::default()
    }

    /// Add an item at the end, through `&self`; its index.
    pub fn push(&self, item: T) -> usize {
        let _one = self.adding.lock().unwrap_or_else(|p| p.into_inner());
        let i = self.len.load(Ordering::Relaxed);
        let (c, o) = locate(i);
        let chunk = self.chunks[c].get_or_init(|| (0..FIRST << c).map(|_| OnceLock::new()).collect());
        if chunk[o].set(item).is_err() {
            unreachable!("a slot past the end is empty");
        }
        self.len.store(i + 1, Ordering::Release);
        i
    }

    pub fn len(&self) -> usize {
        self.len.load(Ordering::Acquire)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn get(&self, i: usize) -> Option<&T> {
        if i >= self.len() {
            return None;
        }
        let (c, o) = locate(i);
        self.chunks[c].get()?[o].get()
    }

    pub fn get_mut(&mut self, i: usize) -> Option<&mut T> {
        if i >= *self.len.get_mut() {
            return None;
        }
        let (c, o) = locate(i);
        self.chunks[c].get_mut()?[o].get_mut()
    }

    pub fn first(&self) -> Option<&T> {
        self.get(0)
    }

    pub fn last(&self) -> Option<&T> {
        self.len().checked_sub(1).and_then(|i| self.get(i))
    }

    pub fn last_mut(&mut self) -> Option<&mut T> {
        let n = *self.len.get_mut();
        n.checked_sub(1).and_then(move |i| self.get_mut(i))
    }

    /// The items there are now, in order (an item added meanwhile may or may not be included).
    pub fn iter(&self) -> impl DoubleEndedIterator<Item = &T> + ExactSizeIterator + Clone + '_ {
        let n = self.len();
        (0..n).map(move |i| {
            let (c, o) = locate(i);
            self.chunks[c].get().and_then(|ch| ch[o].get()).expect("an item below len is set")
        })
    }

    pub fn iter_mut(&mut self) -> impl Iterator<Item = &mut T> + '_ {
        let n = *self.len.get_mut();
        self.chunks.iter_mut().filter_map(|c| c.get_mut()).flat_map(|ch| ch.iter_mut()).take(n).map(|s| s.get_mut().expect("an item below len is set"))
    }

    /// Every item, out of the list, in order; the list is left empty.
    pub fn take_all(&mut self) -> Vec<T> {
        let n = std::mem::replace(self.len.get_mut(), 0);
        let mut out = Vec::with_capacity(n);
        for c in self.chunks.iter_mut() {
            if let Some(ch) = c.get_mut() {
                for s in ch.iter_mut() {
                    if out.len() == n {
                        break;
                    }
                    out.push(s.take().expect("an item below len is set"));
                }
            }
        }
        out
    }

    fn refill(&mut self, items: Vec<T>) {
        for x in items {
            self.push(x);
        }
    }

    /// As `Vec::remove`.
    pub fn remove(&mut self, i: usize) -> T {
        let mut all = self.take_all();
        let x = all.remove(i);
        self.refill(all);
        x
    }

    /// As `Vec::retain`.
    pub fn retain(&mut self, keep: impl FnMut(&T) -> bool) {
        let mut all = self.take_all();
        all.retain(keep);
        self.refill(all);
    }

    /// As `Vec::insert`.
    pub fn insert(&mut self, i: usize, item: T) {
        let mut all = self.take_all();
        all.insert(i, item);
        self.refill(all);
    }
}

impl<T> std::ops::Index<usize> for AppendList<T> {
    type Output = T;
    fn index(&self, i: usize) -> &T {
        let n = self.len();
        self.get(i).unwrap_or_else(|| panic!("index {i} out of range for a list of {n}"))
    }
}

impl<T> std::ops::IndexMut<usize> for AppendList<T> {
    fn index_mut(&mut self, i: usize) -> &mut T {
        let n = *self.len.get_mut();
        self.get_mut(i).unwrap_or_else(|| panic!("index {i} out of range for a list of {n}"))
    }
}

impl<T> FromIterator<T> for AppendList<T> {
    fn from_iter<I: IntoIterator<Item = T>>(items: I) -> Self {
        let mut l = AppendList::new();
        l.refill(items.into_iter().collect());
        l
    }
}

impl<'a, T> IntoIterator for &'a AppendList<T> {
    type Item = &'a T;
    type IntoIter = Box<dyn Iterator<Item = &'a T> + 'a>;
    fn into_iter(self) -> Self::IntoIter {
        Box::new(self.iter())
    }
}

impl<T: std::fmt::Debug> std::fmt::Debug for AppendList<T> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_list().entries(self.iter()).finish()
    }
}

/// A model's sandbox overlays by id (see the module's notes).
pub struct OvMap<V> {
    map: rustc_hash::FxHashMap<u32, V>,
    fresh: AppendList<(u32, V)>,
}

impl<V> Default for OvMap<V> {
    fn default() -> Self {
        OvMap { map: Default::default(), fresh: AppendList::new() }
    }
}

impl<V> OvMap<V> {
    pub fn new() -> Self {
        Self::default()
    }

    fn settled(&self) {
        assert!(self.fresh.is_empty(), "sandboxes opened beside other calls were not taken in before the model was changed");
    }

    /// Add an overlay through `&self`; it waits apart until `settle`.
    pub fn add_fresh(&self, id: u32, v: V) {
        self.fresh.push((id, v));
    }

    /// Whether any overlay waits to be settled.
    pub fn has_fresh(&self) -> bool {
        !self.fresh.is_empty()
    }

    /// The waiting overlays, out of their list; the caller inserts each (`insert`).
    pub fn take_fresh(&mut self) -> Vec<(u32, V)> {
        self.fresh.take_all()
    }

    /// Move the waiting overlays into the map as they are.
    pub fn settle(&mut self) {
        for (id, v) in self.fresh.take_all() {
            self.map.insert(id, v);
        }
    }

    pub fn get(&self, id: &u32) -> Option<&V> {
        self.map.get(id).or_else(|| self.fresh.iter().find(|x| x.0 == *id).map(|x| &x.1))
    }

    pub fn contains_key(&self, id: &u32) -> bool {
        self.get(id).is_some()
    }

    pub fn len(&self) -> usize {
        self.map.len() + self.fresh.len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn keys(&self) -> impl Iterator<Item = &u32> + '_ {
        self.map.keys().chain(self.fresh.iter().map(|x| &x.0))
    }

    pub fn values(&self) -> impl Iterator<Item = &V> + '_ {
        self.map.values().chain(self.fresh.iter().map(|x| &x.1))
    }

    pub fn iter(&self) -> impl Iterator<Item = (&u32, &V)> + '_ {
        self.map.iter().chain(self.fresh.iter().map(|x| (&x.0, &x.1)))
    }

    pub fn insert(&mut self, id: u32, v: V) -> Option<V> {
        self.settled();
        self.map.insert(id, v)
    }

    pub fn remove(&mut self, id: &u32) -> Option<V> {
        self.settled();
        self.map.remove(id)
    }

    pub fn values_mut(&mut self) -> impl Iterator<Item = &mut V> + '_ {
        self.settled();
        self.map.values_mut()
    }
}

impl<V> std::ops::Index<&u32> for OvMap<V> {
    type Output = V;
    fn index(&self, id: &u32) -> &V {
        self.get(id).unwrap_or_else(|| panic!("no sandbox overlay {id}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn locate_walks_the_chunks_in_order() {
        let mut want = (0, 0);
        for i in 0..10_000 {
            assert_eq!(locate(i), want, "item {i}");
            want.1 += 1;
            if want.1 == FIRST << want.0 {
                want = (want.0 + 1, 0);
            }
        }
    }

    #[test]
    fn a_list_grows_through_a_shared_reference_and_keeps_its_order() {
        let mut l: AppendList<u32> = (0..5).collect();
        let first = &l[0] as *const u32;
        for i in 5..1000 {
            assert_eq!(l.push(i), i as usize);
        }
        assert_eq!(&l[0] as *const u32, first, "items do not move");
        assert_eq!(l.iter().copied().collect::<Vec<_>>(), (0..1000).collect::<Vec<_>>());
        assert_eq!(l.remove(3), 3);
        l.retain(|x| x % 2 == 0);
        l.insert(0, 7);
        assert_eq!(l.iter().take(4).copied().collect::<Vec<_>>(), vec![7, 0, 2, 4]);
        assert_eq!(l.len(), 501);
        *l.last_mut().unwrap() = 1;
        assert_eq!(l.last(), Some(&1));
        for x in l.iter_mut() {
            *x += 1;
        }
        assert_eq!(l[0], 8);
        assert_eq!(l.iter_mut().count(), 501);
    }

    #[test]
    fn many_threads_add_at_once_and_every_item_is_there_once() {
        let l: AppendList<usize> = AppendList::new();
        std::thread::scope(|s| {
            for t in 0..8 {
                let l = &l;
                s.spawn(move || {
                    for i in 0..500 {
                        l.push(t * 1000 + i);
                        let _ = l.iter().count(); // reading while others add
                    }
                });
            }
        });
        let mut all: Vec<usize> = l.iter().copied().collect();
        all.sort_unstable();
        assert_eq!(all, (0..8).flat_map(|t| (0..500).map(move |i| t * 1000 + i)).collect::<Vec<_>>());
    }

    #[test]
    fn fresh_overlays_are_seen_and_refuse_changes_until_settled() {
        let mut m: OvMap<&str> = OvMap::new();
        m.insert(1, "a");
        m.add_fresh(2, "b");
        assert_eq!(m.get(&2), Some(&"b"));
        assert_eq!(m.len(), 2);
        assert!(std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| m.remove(&1))).is_err());
        m.settle();
        assert_eq!(m.remove(&2), Some("b"));
        assert!(!m.has_fresh());
    }
}
