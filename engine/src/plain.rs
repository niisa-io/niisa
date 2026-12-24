// SPDX-License-Identifier: AGPL-3.0-only
//! The plain check (docs/plain-check.md, roadmap Order item 0.6): every cell worked out again
//! from the inputs, independently of the engine, and compared with it.
//!
//! A port of the reference evaluator (niisa_ref/evaluator.py) over the compiled `Model`: values
//! in 50-digit decimal as the reference computes them, totals as exact weighted sums of the leaves
//! under them, which rule cells exist found from each rule's drivers (`_populate`), and every read
//! evaluated on demand and memoised. It shares the compiler (the `Model`: rules, references, fans,
//! conditions, weights) and the function table (`Func::eval_dec`, `eval_structure`) with the
//! engine, and nothing else: no leaf store, views, propagation, scheduling, overlays, caches,
//! version history or text seeding. Plain and slow by design: a check, not a server.

use crate::api::Api;
use crate::dec::Dec;
use crate::functions::Func;
use crate::key::Key;
use crate::meta::normalise;
use crate::model::{Cond, Expr, LeafFn, Model, NO_ELEMENT};
use crate::num::{pow10, Q};
use num_traits::ToPrimitive;
use rustc_hash::{FxHashMap, FxHashSet};
use serde_json::{json, Value};
use std::cell::RefCell;

#[derive(Clone, Debug)]
enum Val {
    Num(Dec),
    Text(String),
}

type Cell = Vec<u32>;
/// allocate's group of a cell: (pool cell, total cell, scale) when its driver counts in the
/// total, else the cell alone (evaluator.py `_allocate_key`).
type GroupKey = (u8, Cell, Cell, u32, Cell);

pub struct Plain<'m> {
    m: &'m Model,
    /// Per cube: the input cells (numbers at their scale, text as text).
    inputs: Vec<FxHashMap<Cell, Val>>,
    /// Per cube: the leaf cells that may hold a value (numeric inputs and the cells rules may
    /// calculate), as evaluator.py `populated`.
    populated: Vec<FxHashSet<Cell>>,
    /// Per dimension (model.dims): element by normalised name, and by normalised alias.
    names: Vec<FxHashMap<String, u32>>,
    aliases: Vec<FxHashMap<String, u32>>,
    memo: RefCell<Vec<FxHashMap<Cell, Option<Val>>>>,
    groups: RefCell<FxHashMap<(usize, usize), FxHashMap<GroupKey, Vec<Cell>>>>,
}

fn q_dec(q: Q) -> Dec {
    Dec::from_big(q.n.into(), 0).div(&Dec::from_big(q.d.into(), 0))
}

/// An exact decimal (a cell's value at its scale) as a fraction.
fn dec_q(d: &Dec) -> Q {
    let n = d.quantize(18).to_i128().expect("a value of at most 18 places that fits");
    Q::new(n, pow10(18))
}

fn num(v: &Option<Val>) -> Dec {
    match v {
        Some(Val::Num(d)) => d.clone(),
        _ => Dec::zero(),
    }
}

impl<'m> Plain<'m> {
    /// The plain evaluator over an opened model's inputs: its stored leaf cells that no rule
    /// calculates (the companions' held inputs among them) and its text cells.
    pub fn new<K: Key>(api: &'m Api<K>) -> Plain<'m> {
        let eng = &api.engine;
        let m = &eng.model;
        let mut inputs: Vec<FxHashMap<Cell, Val>> = vec![FxHashMap::default(); m.cubes.len()];
        for (ci, inp) in inputs.iter_mut().enumerate() {
            let n = m.ndims(ci);
            for (k, v) in eng.leaf_cells_in(None, ci).unwrap_or_default() {
                let mut c = vec![0u32; n];
                k.unpack(&eng.cubes[ci].packer, &mut c);
                if v != 0 && m.winning(ci, &c, true).is_none() {
                    inp.insert(c.clone(), Val::Num(Dec::scaled(v as i128, m.store_scale(ci, &c))));
                }
            }
            for (c, id) in api.text.cells(None, ci) {
                inp.insert(c, Val::Text(crate::text::get(id).to_string()));
            }
        }
        let mut names = vec![FxHashMap::default(); m.dims.len()];
        for (d, dim) in m.dims.iter().enumerate() {
            for (e, name) in dim.names.iter().enumerate() {
                names[d].entry(normalise(name)).or_insert(e as u32);
            }
        }
        // Aliases: the text of each alias attribute, in the dimension's attribute cube.
        let mut aliases = vec![FxHashMap::default(); m.dims.len()];
        for (ci, cube) in api.meta.cubes.iter().enumerate() {
            let Some(of) = cube.of.as_ref().filter(|_| cube.kind == "attribute") else { continue };
            let Some(dm) = api.meta.dimensions.iter().position(|d| &d.name == of) else { continue };
            let Some(d) = m.dims.iter().position(|x| x.name == api.meta.dimensions[dm].name) else { continue };
            let kinds = &api.meta.dimensions[dm].attributes;
            for (c, v) in &inputs[ci] {
                if let (Val::Text(t), Some(a)) = (v, kinds.get(c[1] as usize)) {
                    if a.1 == "alias" {
                        aliases[d].entry(normalise(t)).or_insert(c[0]);
                    }
                }
            }
        }
        let populated = inputs.iter().map(|inp| inp.iter().filter(|(_, v)| matches!(v, Val::Num(_))).map(|(c, _)| c.clone()).collect()).collect();
        let mut p = Plain { m, inputs, populated, names, aliases, memo: RefCell::new(vec![FxHashMap::default(); m.cubes.len()]),
                            groups: RefCell::new(FxHashMap::default()) };
        p.populate();
        p
    }

    // ----- which leaf cells rules may calculate (evaluator.py _populate) -------------------------
    fn populate(&mut self) {
        let m = self.m;
        let mut order: Vec<(usize, usize, usize)> =
            m.cubes.iter().enumerate().flat_map(|(ci, c)| c.rules.iter().enumerate().map(move |(ri, r)| (r.rank, ci, ri))).collect();
        order.sort();
        loop {
            let before: usize = self.populated.iter().map(|s| s.len()).sum();
            for &(_, ci, ri) in &order {
                let new = self.driven(ci, ri);
                self.populated[ci].extend(new);
            }
            if self.populated.iter().map(|s| s.len()).sum::<usize>() == before {
                break;
            }
        }
    }

    fn driven(&self, ci: usize, ri: usize) -> Vec<Cell> {
        let m = self.m;
        let rule = &m.cubes[ci].rules[ri];
        if !rule.leaves {
            return Vec::new(); // calculates no leaf cells
        }
        let n = m.ndims(ci);
        let mut out = Vec::new();
        if rule.cond.everywhere() && rule.stet_ref.is_none() {
            let fans: Vec<(usize, Vec<u32>)> = (0..n).map(|p| (p, rule.fan[p].clone())).collect();
            product(&vec![0u32; n], &fans, &mut out);
            return out;
        }
        for (fi, rf) in rule.refs.iter().enumerate() {
            if !rule.chosen[fi] {
                continue;
            }
            let src = rf.cube;
            let sd = m.ndims(src);
            let under = |pos: usize, e: u32| -> Vec<bool> {
                let dim = m.dim(src, pos);
                (0..dim.n() as u32).map(|x| dim.is_leaf[x as usize] && dim.is_under(x, e)).collect()
            };
            let set = |v: &[u32], size: usize| -> Vec<bool> {
                let mut s = vec![false; size];
                v.iter().for_each(|&x| s[x as usize] = true);
                s
            };
            let mut matches: Vec<(usize, Vec<bool>)> = Vec::new();
            let mut mapping: Vec<(usize, usize)> = Vec::new();
            let mut fan: Vec<(usize, Vec<u32>)> = Vec::new();
            let lookups: Vec<usize> = rf.lookups.iter().map(|l| l.0).collect();
            if rf.same_cube {
                for pos in 0..n {
                    if lookups.contains(&pos) {
                        fan.push((pos, rule.fan[pos].clone()));
                    } else if let Some(&(_, e)) = rf.overrides.iter().find(|o| o.0 == pos) {
                        matches.push((pos, under(pos, e)));
                        fan.push((pos, rule.fan[pos].clone()));
                    } else {
                        if let Some(t) = &rule.target[pos] {
                            let leaves: Vec<bool> = t.iter().enumerate().map(|(x, &b)| b && m.dim(ci, pos).is_leaf[x]).collect();
                            matches.push((pos, leaves));
                        }
                        mapping.push((pos, pos));
                    }
                }
            } else {
                for &(p, e) in &rf.overrides {
                    matches.push((p, under(p, e)));
                }
                for pos in 0..n {
                    match rf.shared.iter().find(|s| s.1 == pos && !rf.overrides.iter().any(|o| o.0 == s.0)) {
                        Some(&(theirs, _)) => {
                            matches.push((theirs, set(&rule.fan[pos], m.dim(src, theirs).n())));
                            mapping.push((pos, theirs));
                        }
                        None => fan.push((pos, rule.fan[pos].clone())),
                    }
                }
            }
            let mut cells: Vec<&Cell> = self.populated[src].iter().collect();
            if rf.text {
                cells.extend(self.inputs[src].iter().filter(|(_, v)| matches!(v, Val::Text(_))).map(|(c, _)| c));
            }
            for cell in cells {
                if cell.len() != sd || !matches.iter().all(|(p, ok)| ok[cell[*p] as usize]) {
                    continue;
                }
                let mut base = vec![0u32; n];
                for &(mine, theirs) in &mapping {
                    base[mine] = cell[theirs];
                }
                product(&base, &fan, &mut out);
            }
        }
        out
    }

    // ----- reading a cell (evaluator.py _get) -----------------------------------------------------
    fn get(&self, c: usize, coord: &[u32]) -> Option<Val> {
        if let Some(v) = self.memo.borrow()[c].get(coord) {
            return v.clone();
        }
        let m = self.m;
        let is_leaf = m.is_leaf_coord(c, coord);
        let t = m.cell_type(c, coord);
        let v = match m.winning(c, coord, is_leaf) {
            Some(ri) if self.stets(c, ri, coord) => {
                if is_leaf {
                    let held = m.cubes[c].held.expect("a companion holds the inputs under a rule with stet");
                    self.inputs[held].get(coord).cloned()
                } else {
                    self.consolidate(c, coord)
                }
            }
            Some(ri) if is_leaf && !self.exists(c, ri, coord) => None,
            Some(ri) if is_leaf && !t.float && !t.text && self.allocate_refs(c, ri).is_some() => self.allocated(c, ri, coord),
            Some(ri) => coerce(self.eval(c, ri, &m.cubes[c].rules[ri].expr, coord), t.float, t.text, t.scale),
            None if is_leaf => self.inputs[c].get(coord).cloned(),
            None => self.consolidate(c, coord),
        };
        self.memo.borrow_mut()[c].insert(coord.to_vec(), v.clone());
        v
    }

    fn consolidate(&self, c: usize, coord: &[u32]) -> Option<Val> {
        let m = self.m;
        let t = m.cell_type(c, coord);
        if t.float || t.text {
            return None;
        }
        let tables: Vec<Option<crate::model::WTable>> = (0..coord.len()).map(|p| {
            let dim = m.dim(c, p);
            (!dim.is_leaf[coord[p] as usize]).then(|| {
                let w = dim.weight_table(coord[p]);
                crate::model::WTable { num: w.num.clone(), den: w.den, under: w.under.clone() }
            })
        }).collect();
        let mut total = Q::ZERO;
        for leaf in &self.populated[c] {
            let mut factor = Q::new(1, 1);
            let mut inside = true;
            for (p, tb) in tables.iter().enumerate() {
                match tb {
                    None => {
                        if leaf[p] != coord[p] {
                            inside = false;
                            break;
                        }
                    }
                    Some(w) => {
                        let x = w.num[leaf[p] as usize];
                        if x == 0 {
                            inside = false;
                            break;
                        }
                        factor = factor.try_mul(Q::new(x as i128, w.den as i128)).expect("a weight that fits");
                    }
                }
            }
            if !inside {
                continue;
            }
            if let Some(Val::Num(d)) = self.get(c, leaf) {
                total = total.try_add(dec_q(&d).try_mul(factor).expect("a product that fits")).expect("a total that fits");
            }
        }
        let r = total.round_scaled(t.scale);
        (r != 0).then(|| Val::Num(Dec::scaled(r, t.scale)))
    }

    // ----- rule cells ------------------------------------------------------------------------
    fn ref_cell(&self, c: usize, ri: usize, fi: usize, coord: &[u32]) -> Option<Cell> {
        let rf = &self.m.cubes[c].rules[ri].refs[fi];
        let mut t = rf.cell(self.m.ndims(rf.cube), coord);
        for (p, node) in &rf.lookups {
            t[*p] = self.lookup(c, ri, node, self.m.cubes[rf.cube].dims[*p], coord)?;
        }
        Some(t)
    }

    fn read(&self, c: usize, ri: usize, fi: usize, coord: &[u32]) -> Option<Val> {
        let cube = self.m.cubes[c].rules[ri].refs[fi].cube;
        self.ref_cell(c, ri, fi, coord).and_then(|cell| self.get(cube, &cell))
    }

    /// The element a lookup names (rules.py element_named): parent() by the hierarchy, a text by
    /// name or alias, a whole number by its digits.
    fn lookup(&self, c: usize, ri: usize, node: &Expr, d: usize, coord: &[u32]) -> Option<u32> {
        match node {
            Expr::Parent(p, up, _) => up.get(coord[*p] as usize).copied().filter(|&e| e != NO_ELEMENT),
            Expr::Ref(i) => {
                let name = match self.read(c, ri, *i, coord)? {
                    Val::Text(t) => t,
                    Val::Num(x) => {
                        let q = dec_q(&x);
                        if q.n % q.d != 0 {
                            return None;
                        }
                        (q.n / q.d).to_string()
                    }
                };
                let key = normalise(&name);
                self.names[d].get(&key).or_else(|| self.aliases[d].get(&key)).copied()
            }
            _ => unreachable!("a lookup is a reference or parent()"),
        }
    }

    fn element(&self, c: usize, ri: usize, e: &Expr, coord: &[u32]) -> i128 {
        let eid = match e {
            Expr::Parent(p, up, _) => up.get(coord[*p] as usize).copied().filter(|&x| x != NO_ELEMENT),
            Expr::Lookup(x, p) => self.lookup(c, ri, x, self.m.cubes[c].dims[*p], coord),
            _ => unreachable!(),
        };
        eid.map_or(-1, |x| x as i128)
    }

    fn text_at(&self, c: usize, ri: usize, fi: usize, coord: &[u32]) -> Option<String> {
        match self.read(c, ri, fi, coord)? {
            Val::Text(t) => Some(t),
            Val::Num(_) => None,
        }
    }

    fn exists(&self, c: usize, ri: usize, coord: &[u32]) -> bool {
        fn holds(p: &Plain, c: usize, ri: usize, cond: &Cond, coord: &[u32]) -> bool {
            match cond {
                Cond::Atom(fi) => p.read(c, ri, *fi, coord).is_some(),
                Cond::And(v) => v.iter().all(|x| holds(p, c, ri, x, coord)),
                Cond::Or(v) => v.iter().any(|x| holds(p, c, ri, x, coord)),
            }
        }
        holds(self, c, ri, &self.m.cubes[c].rules[ri].cond, coord)
    }

    /// Does the rule stet at the cell (rules.py stets): only the conditions on the way evaluated.
    fn stets(&self, c: usize, ri: usize, coord: &[u32]) -> bool {
        let rule = &self.m.cubes[c].rules[ri];
        if rule.stet_ref.is_none() {
            return false;
        }
        let mut node = &rule.expr;
        loop {
            match node {
                Expr::Stet => return true,
                Expr::Call(Func::If, a) => node = if self.eval(c, ri, &a[0], coord).is_zero() { &a[2] } else { &a[1] },
                Expr::Call(Func::IfEmpty, a) => {
                    if !self.eval(c, ri, &a[0], coord).is_zero() {
                        return false;
                    }
                    node = &a[1];
                }
                _ => return false,
            }
        }
    }

    fn eval(&self, c: usize, ri: usize, e: &Expr, coord: &[u32]) -> Dec {
        match e {
            Expr::Num(q, _) => q_dec(*q),
            Expr::Elem(p, x) => Dec::from_int(x.unwrap_or(coord[*p]) as i64),
            Expr::Parent(..) | Expr::Lookup(..) => Dec::from_int(self.element(c, ri, e, coord) as i64),
            Expr::TextIs(i, name, neg) => {
                let same = self.text_at(c, ri, *i, coord).is_some_and(|t| normalise(&t) == normalise(name));
                Dec::from_int((same != *neg) as i64)
            }
            Expr::Date(i, _) => Dec::from_int(self.text_at(c, ri, *i, coord).and_then(|t| crate::dates::serial(&t)).unwrap_or(0)),
            Expr::Leaves(f, i, pos) => self.leaves(c, ri, *f, *i, *pos, coord),
            Expr::Call(f, args) if f.spec().takes_elements => {
                let id = |a: &Expr| -> (usize, i128) {
                    match a {
                        Expr::Elem(p, x) => (*p, x.unwrap_or(coord[*p]) as i128),
                        Expr::Parent(p, _, _) | Expr::Lookup(_, p) => (*p, self.element(c, ri, a, coord)),
                        _ => unreachable!("typed() gives these functions elements"),
                    }
                };
                let pos = id(&args[0]).0;
                let ids: Vec<i128> = args.iter().map(|a| id(a).1).collect();
                if ids.iter().any(|&x| x < 0) {
                    return Dec::zero();
                }
                Dec::from_int(f.eval_structure(self.m.dim(c, pos), &ids.iter().map(|&x| x as u32).collect::<Vec<_>>()))
            }
            Expr::Call(Func::If, a) => {
                let branch = if self.eval(c, ri, &a[0], coord).is_zero() { &a[2] } else { &a[1] };
                self.eval(c, ri, branch, coord)
            }
            Expr::Call(Func::IfEmpty, a) => {
                let x = self.eval(c, ri, &a[0], coord);
                if x.is_zero() { self.eval(c, ri, &a[1], coord) } else { x }
            }
            Expr::Ref(i) => num(&self.read(c, ri, *i, coord)),
            Expr::Stet => unreachable!("stet is reached only where the rule stets"),
            Expr::Bin(op, l, r) => {
                let (a, b) = (self.eval(c, ri, l, coord), self.eval(c, ri, r, coord));
                match op {
                    '+' => a.add(&b),
                    '-' => a.sub(&b),
                    _ => a.mul(&b),
                }
            }
            Expr::Neg(x) => Dec::zero().sub(&self.eval(c, ri, x, coord)),
            Expr::Call(f, args) => f.eval_dec(args.iter().map(|a| self.eval(c, ri, a, coord)).collect()),
        }
    }

    /// avgleaves, countleaves, lastleaf (evaluator.py _leaves).
    fn leaves(&self, c: usize, ri: usize, f: LeafFn, fi: usize, pos: Option<usize>, coord: &[u32]) -> Dec {
        let src = self.m.cubes[c].rules[ri].refs[fi].cube;
        let Some(mut target) = self.ref_cell(c, ri, fi, coord) else { return Dec::zero() };
        if let (LeafFn::Last, Some(p)) = (f, pos) {
            let dim = self.m.dim(src, p);
            let mut e = target[p];
            while let Some(&(last, _)) = dim.children[e as usize].last() {
                e = last;
            }
            target[p] = e;
        }
        let mut total = Q::ZERO;
        let mut count = 0i64;
        for leaf in &self.populated[src] {
            let mut factor = Q::new(1, 1);
            let mut inside = true;
            for p in 0..target.len() {
                let dim = self.m.dim(src, p);
                let w = if dim.is_leaf[target[p] as usize] {
                    (leaf[p] == target[p]) as i32
                } else {
                    let t = dim.weight_table(target[p]);
                    if t.num[leaf[p] as usize] != 0 {
                        factor = factor.try_mul(Q::new(t.num[leaf[p] as usize] as i128, t.den as i128)).expect("a weight that fits");
                    }
                    t.num[leaf[p] as usize]
                };
                if w == 0 {
                    inside = false;
                    break;
                }
            }
            if !inside {
                continue;
            }
            if let Some(Val::Num(d)) = self.get(src, leaf) {
                if !d.is_zero() {
                    total = total.try_add(dec_q(&d).try_mul(factor).expect("fits")).expect("fits");
                    count += 1;
                }
            }
        }
        match f {
            LeafFn::Count => Dec::from_int(count),
            LeafFn::Last => q_dec(total),
            LeafFn::Avg if count == 0 => Dec::zero(),
            LeafFn::Avg => q_dec(total).div(&Dec::from_int(count)),
        }
    }

    // ----- allocate (evaluator.py _allocated) --------------------------------------------------
    fn allocate_refs(&self, c: usize, ri: usize) -> Option<(usize, usize, usize)> {
        match &self.m.cubes[c].rules[ri].expr {
            Expr::Call(Func::Allocate, a) => match (&a[0], &a[1], &a[2]) {
                (Expr::Ref(p), Expr::Ref(d), Expr::Ref(t)) => Some((*p, *d, *t)),
                _ => None,
            },
            _ => None,
        }
    }

    fn group_key(&self, c: usize, ri: usize, coord: &[u32]) -> GroupKey {
        let (pf, df, tf) = self.allocate_refs(c, ri).unwrap();
        let refs = &self.m.cubes[c].rules[ri].refs;
        let scale = self.m.cell_type(c, coord).scale;
        let (dc, tc) = (self.ref_cell(c, ri, df, coord), self.ref_cell(c, ri, tf, coord));
        let under = match (&dc, &tc) {
            (Some(d), Some(t)) if refs[df].cube == refs[tf].cube => (0..d.len()).all(|p| {
                let dim = self.m.dim(refs[tf].cube, p);
                d[p] == t[p] || (dim.is_leaf[d[p] as usize] && !dim.is_leaf[t[p] as usize] && dim.weight_table(t[p]).num[d[p] as usize] != 0)
            }),
            _ => false,
        };
        if under {
            (0, self.ref_cell(c, ri, pf, coord).unwrap_or_default(), tc.unwrap(), scale, Vec::new())
        } else {
            (1, Vec::new(), Vec::new(), scale, coord.to_vec())
        }
    }

    fn allocated(&self, c: usize, ri: usize, coord: &[u32]) -> Option<Val> {
        let m = self.m;
        if !self.groups.borrow().contains_key(&(c, ri)) {
            let mut cells: Vec<&Cell> = self.populated[c].iter().collect();
            cells.sort();
            let mut g: FxHashMap<GroupKey, Vec<Cell>> = FxHashMap::default();
            for x in cells {
                let t = m.cell_type(c, x);
                if m.is_leaf_coord(c, x) && m.winning(c, x, true) == Some(ri) && !t.float && !t.text && !self.stets(c, ri, x) && self.exists(c, ri, x) {
                    g.entry(self.group_key(c, ri, x)).or_default().push(x.clone());
                }
            }
            self.groups.borrow_mut().insert((c, ri), g);
        }
        let key = self.group_key(c, ri, coord);
        let members = self.groups.borrow()[&(c, ri)].get(&key).cloned().unwrap_or_else(|| vec![coord.to_vec()]);
        let (pf, df, tf) = self.allocate_refs(c, ri).unwrap();
        let scale = key.3;
        let total = dec_q(&num(&self.read(c, ri, tf, coord)));
        let mut values: Vec<Option<Val>> = vec![None; members.len()];
        if !total.is_zero() {
            let pool = dec_q(&num(&self.read(c, ri, pf, coord)));
            let unit = Q::new(pow10(scale), 1);
            let units: Vec<Q> = members.iter().map(|x| {
                pool.try_mul(dec_q(&num(&self.read(c, ri, df, x)))).and_then(|v| v.try_div(total)).and_then(|v| v.try_mul(unit)).expect("a share that fits")
            }).collect();
            let sum = units.iter().fold(Q::ZERO, |a, u| a.try_add(*u).expect("a sum that fits"));
            let mut floors: Vec<i128> = units.iter().map(|u| u.n.div_euclid(u.d)).collect();
            let rems: Vec<Q> = units.iter().zip(&floors).map(|(u, f)| Q::new(u.n - f * u.d, u.d)).collect();
            let mut order: Vec<usize> = (0..members.len()).collect();
            order.sort_by(|&a, &b| rems[b].cmp_q(rems[a]).then(members[a].cmp(&members[b])));
            let left = sum.round_scaled(0) - floors.iter().sum::<i128>();
            for &i in order.iter().take(left.max(0) as usize) {
                floors[i] += 1;
            }
            values = floors.iter().map(|&f| (f != 0).then(|| Val::Num(Dec::scaled(f, scale)))).collect();
        }
        let mut mine = None;
        let mut memo = self.memo.borrow_mut();
        for (x, v) in members.iter().zip(values) {
            if x.as_slice() == coord {
                mine = v.clone();
            }
            memo[c].insert(x.clone(), v);
        }
        mine
    }
}

/// Every cell `base` gives, with the `fan` positions taking each of their elements.
fn product(base: &[u32], fan: &[(usize, Vec<u32>)], out: &mut Vec<Cell>) {
    let mut cell = base.to_vec();
    fn go(cell: &mut Vec<u32>, fan: &[(usize, Vec<u32>)], i: usize, out: &mut Vec<Cell>) {
        if i == fan.len() {
            out.push(cell.clone());
            return;
        }
        for &e in &fan[i].1 {
            cell[fan[i].0] = e;
            go(cell, fan, i + 1, out);
        }
    }
    go(&mut cell, fan, 0, out);
}

/// A rule result as its cell's type keeps it (evaluator.py coerce): rounded half to even at the
/// scale of a fixed cell; zero is empty.
fn coerce(d: Dec, float: bool, text: bool, scale: u32) -> Option<Val> {
    if text || d.is_zero() {
        return None;
    }
    if float {
        return Some(Val::Num(d));
    }
    let n = d.quantize(scale);
    if n == num_bigint::BigInt::from(0) {
        return None;
    }
    Some(Val::Num(Dec::from_big(n, scale)))
}

fn scaled_at(d: &Dec, scale: u32) -> i128 {
    d.quantize(scale).to_i128().unwrap_or(i128::MAX)
}

/// `niisa audit`: every stored leaf cell of every cube compared both ways with the plain
/// evaluator's, then a seeded sample of totals (and cells rules calculate on read). Values are
/// compared exactly at the cell's store scale (floats to 12 significant digits).
pub fn audit<K: Key>(api: &Api<K>, sample: usize, seed: u64) -> Value {
    let t = std::time::Instant::now();
    let plain = Plain::new(api);
    let built = t.elapsed().as_secs_f64();
    let eng = &api.engine;
    let m = &eng.model;
    let mut mismatches: Vec<Value> = Vec::new();
    let mut cubes = Vec::new();
    let mut total_bad = 0usize;
    let mut rng = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
    let mut next = move || {
        rng = rng.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (rng >> 33) as usize
    };
    let show = |v: Option<String>| v.map_or(Value::Null, Value::from);
    for ci in 0..m.cubes.len() {
        let n = m.ndims(ci);
        let mut engine_cells: FxHashMap<Cell, i128> = FxHashMap::default();
        for (k, v) in eng.leaf_cells_in(None, ci).unwrap_or_default() {
            let mut c = vec![0u32; n];
            k.unpack(&eng.cubes[ci].packer, &mut c);
            if v != 0 && !m.cell_type(ci, &c).float {
                engine_cells.insert(c, v as i128);
            }
        }
        let mut plain_cells: FxHashMap<Cell, i128> = FxHashMap::default();
        let mut candidates: Vec<Cell> = plain.populated[ci].iter().cloned().collect();
        candidates.extend(plain.inputs[ci].keys().cloned());
        for c in candidates {
            let t = m.cell_type(ci, &c);
            if t.float || t.text || !m.is_leaf_coord(ci, &c) {
                continue;
            }
            if let Some(Val::Num(d)) = plain.get(ci, &c) {
                let v = scaled_at(&d, m.store_scale(ci, &c));
                if v != 0 {
                    plain_cells.insert(c, v);
                }
            }
        }
        let mut bad = 0usize;
        let mut report = |c: &Cell, e: Option<i128>, p: Option<i128>, what: &str, mismatches: &mut Vec<Value>| {
            bad += 1;
            if mismatches.len() < 20 {
                let s = m.store_scale(ci, c);
                let rule = m.winning(ci, c, m.is_leaf_coord(ci, c)).map(|ri| m.cubes[ci].rules[ri].name.clone());
                mismatches.push(json!({"cube": m.cubes[ci].name, "cell": m.names(ci, c), "what": what, "rule": rule,
                                       "engine": show(e.map(|v| Dec::scaled(v, s).plain())), "plain": show(p.map(|v| Dec::scaled(v, s).plain()))}));
            }
        };
        for (c, &p) in &plain_cells {
            match engine_cells.get(c) {
                Some(&e) if e == p => {}
                e => report(c, e.copied(), Some(p), "leaf", &mut mismatches),
            }
        }
        for (c, &e) in &engine_cells {
            if !plain_cells.contains_key(c) {
                report(c, Some(e), None, "leaf", &mut mismatches);
            }
        }
        // A seeded sample: a populated leaf with some positions lifted to a total above it.
        let leaves: Vec<&Cell> = {
            let mut v: Vec<&Cell> = plain.populated[ci].iter().collect();
            v.sort();
            v
        };
        let mut totals = 0usize;
        for _ in 0..if leaves.is_empty() { 0 } else { sample } {
            let mut c = leaves[next() % leaves.len()].clone();
            for (p, x) in c.iter_mut().enumerate() {
                let dim = m.dim(ci, p);
                if next() % 2 == 0 {
                    let above: Vec<u32> = (0..dim.n() as u32).filter(|&g| !dim.is_leaf[g as usize] && dim.is_under(*x, g)).collect();
                    if !above.is_empty() {
                        *x = above[next() % above.len()];
                    }
                }
            }
            let t = m.cell_type(ci, &c);
            if t.text {
                continue;
            }
            totals += 1;
            let e = eng.read(ci, &c);
            let p = plain.get(ci, &c);
            let same = match (&e, &p) {
                (None, None) => true,
                (Some(q), Some(Val::Num(d))) if t.float => {
                    let (a, b) = (q.to_f64(), dec_q(d).to_f64());
                    (a - b).abs() <= 1e-12 * a.abs().max(b.abs()).max(1.0)
                }
                (Some(q), Some(Val::Num(d))) => q.round_scaled(t.scale) == scaled_at(d, t.scale),
                (Some(q), None) => q.is_zero(),
                _ => false,
            };
            if !same {
                let (e, p) = (e.map(|q| q.round_scaled(t.scale)), match p {
                    Some(Val::Num(d)) => Some(scaled_at(&d, t.scale)),
                    _ => None,
                });
                bad += 1;
                if mismatches.len() < 20 {
                    let rule = m.winning(ci, &c, m.is_leaf_coord(ci, &c)).map(|ri| m.cubes[ci].rules[ri].name.clone());
                    mismatches.push(json!({"cube": m.cubes[ci].name, "cell": m.names(ci, &c), "what": "total", "rule": rule,
                                           "engine": show(e.map(|v| Dec::scaled(v, t.scale).plain())), "plain": show(p.map(|v| Dec::scaled(v, t.scale).plain()))}));
                }
            }
        }
        total_bad += bad;
        cubes.push(json!({"cube": m.cubes[ci].name, "leaf_cells": engine_cells.len(), "plain_leaf_cells": plain_cells.len(),
                          "totals_sampled": totals, "mismatches": bad}));
    }
    json!({"ok": total_bad == 0, "mismatches": total_bad, "first_mismatches": mismatches, "cubes": cubes,
           "plain_build_seconds": built, "seconds": t.elapsed().as_secs_f64()})
}
