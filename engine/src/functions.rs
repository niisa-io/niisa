// SPDX-License-Identifier: AGPL-3.0-only
//! The rule function registry (stage plan 4b.1), the twin of niisa_ref/functions.py: one entry per
//! function or operator says everything about it, and the parser, the cell analysis (which cells
//! exist), the evaluators and explain read the entry. `niisa functions` prints the table as JSON,
//! and tests/test_functions_4b1.py fails when it differs from the reference's. A new function is
//! an entry, a `Func` variant and its two evaluations, all in this file.

use crate::dec::Dec;
use crate::num::Q;
use serde_json::{json, Value};

/// Which arguments decide whether a leaf rule cell exists (rules.py condition_tree).
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Existence {
    /// The first argument decides (abs, a division's numerator, round, ^).
    First,
    /// Any argument can make the result non-empty (min, max, comparisons, or, ifempty).
    Any,
    /// Every argument must be non-empty (and).
    All,
    /// Any branch after the condition (if); when no branch reads a cell, the condition.
    Branches,
    /// The arguments do not decide (not, isempty): the call counts as a constant.
    Never,
}

impl Existence {
    fn name(self) -> &'static str {
        match self {
            Existence::First => "first",
            Existence::Any => "any",
            Existence::All => "all",
            Existence::Branches => "branches",
            Existence::Never => "none",
        }
    }
}

/// Whether a rule may call it by name: always, in format 0 only (safe_div, which format 1 writes
/// '/'), or never (operators).
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum ByName {
    Always,
    Format0,
    Never,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Func {
    SafeDiv,
    Allocate,
    Min,
    Max,
    Abs,
    If,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    And,
    Or,
    Not,
    IsEmpty,
    IfEmpty,
    Round,
    Pow,
    IsLeaf,
    Level,
    IsAncestor,
    Days,
    Overlap,
    AvgLeaves,
    CountLeaves,
    LastLeaf,
}

pub struct Function {
    pub func: Func,
    pub name: &'static str,
    /// Fewest and most arguments (None: any number).
    pub low: usize,
    pub high: Option<usize>,
    pub existence: Existence,
    summary: &'static str,
    pub example: &'static str,
    pub by_name: ByName,
    /// How a rule writes it between (or before) its operands.
    pub operator: Option<&'static str>,
    /// Zero when every argument is zero, so a non-zero result proves the cell exists.
    pub keeps_zero: bool,
    /// A tiny change in an argument makes a tiny change in the result.
    pub continuous: bool,
    /// The result can need rounding to 50 digits.
    pub rounds: bool,
    /// Takes elements (ids) and reads the hierarchy: evaluated by `eval_structure`.
    pub takes_elements: bool,
    /// = and <> also compare two elements of one dimension.
    pub compares_elements: bool,
    /// Its value can change with a structure change, so Rust recalculates it on any.
    pub reads_structure: bool,
    /// Reads the stored leaves under a total (avgleaves, countleaves, lastleaf): the engine
    /// evaluates it (Expr::Leaves); rules for totals only.
    pub reads_leaves: bool,
}

#[allow(clippy::too_many_arguments)]
const fn entry(func: Func, name: &'static str, low: usize, high: Option<usize>, existence: Existence, summary: &'static str,
               example: &'static str) -> Function {
    Function { func, name, low, high, existence, summary, example, by_name: ByName::Always, operator: None,
               keeps_zero: true, continuous: true, rounds: false, takes_elements: false, compares_elements: false, reads_structure: false,
               reads_leaves: false }
}

const fn compare(func: Func, op: &'static str, summary: &'static str, example: &'static str) -> Function {
    let elements = matches!(func, Func::Eq | Func::Ne);
    Function { by_name: ByName::Never, operator: Some(op), keeps_zero: false, continuous: false, compares_elements: elements,
               ..entry(func, op, 2, Some(2), Existence::Any, summary, example) }
}

/// The maximum |n| of a ^ n, and of round's n (functions.py MAX_POWER, ROUND_DIGITS).
const MAX_POWER: i64 = 1000;
const ROUND_DIGITS: i64 = 18;
const PREC: i64 = 50;

#[allow(clippy::too_many_arguments)]
const fn structure(func: Func, name: &'static str, low: usize, high: usize, summary: &'static str, example: &'static str) -> Function {
    Function { keeps_zero: false, continuous: false, takes_elements: true, reads_structure: true,
               ..entry(func, name, low, Some(high), Existence::Never, summary, example) }
}

pub const REGISTRY: [Function; 27] = [
    Function { by_name: ByName::Format0, operator: Some("/"), rounds: true,
               ..entry(Func::SafeDiv, "safe_div", 2, Some(2), Existence::First,
                       "a divided by b; empty when b is zero or empty, never an error (format 1 writes a / b)",
                       "[Margin] / [Revenue]") },
    Function { rounds: true,
               ..entry(Func::Allocate, "allocate", 3, Some(3), Existence::All,
                       "shares a pool out in proportion to driver / driver total, rounding each pool's parts together so they sum to the pool (the whole expression of a rule for leaves)",
                       "allocate(Rebates![Total Rebates], [Gross Sales], [Gross Sales, Customer:Total Customers])") },
    entry(Func::Min, "min", 2, None, Existence::Any, "the smallest of its arguments (empty counts as zero)",
          "min([Local Amt] * FX![Rate], 350)"),
    entry(Func::Max, "max", 2, None, Existence::Any, "the largest of its arguments (empty counts as zero)",
          "max([Forecast], 0)"),
    entry(Func::Abs, "abs", 1, Some(1), Existence::First, "the value without its sign", "abs([Variance])"),
    Function { continuous: false,
               ..entry(Func::If, "if", 3, Some(3), Existence::Branches,
                       "b where the condition is true (non-zero), else c; the cell exists where a branch can be non-empty",
                       "if([Sales] > 100, [Sales] * 0.05, 0)") },
    compare(Func::Eq, "=", "1 where a equals b, else 0 (empty counts as zero)", "[Actual] = [Budget]"),
    compare(Func::Ne, "<>", "1 where a differs from b, else 0; also written !=", "[Actual] <> [Budget]"),
    compare(Func::Lt, "<", "1 where a is less than b, else 0", "[Stock] < [Reorder Level]"),
    compare(Func::Le, "<=", "1 where a is at most b, else 0", "[Spend] <= [Limit]"),
    compare(Func::Gt, ">", "1 where a is greater than b, else 0", "[Sales] > 100"),
    compare(Func::Ge, ">=", "1 where a is at least b, else 0", "[Hours] >= 38"),
    Function { by_name: ByName::Never, operator: Some("and"), continuous: false,
               ..entry(Func::And, "and", 2, Some(2), Existence::All, "1 where both sides are true (non-zero), else 0",
                       "[Sales] > 0 and [Margin] < 0") },
    Function { by_name: ByName::Never, operator: Some("or"), continuous: false,
               ..entry(Func::Or, "or", 2, Some(2), Existence::Any, "1 where either side is true (non-zero), else 0",
                       "[Sales] > 0 or [Orders] > 0") },
    Function { by_name: ByName::Never, operator: Some("not"), keeps_zero: false, continuous: false,
               ..entry(Func::Not, "not", 1, Some(1), Existence::Never, "1 where its argument is false (zero or empty), else 0",
                       "not [Closed]") },
    Function { keeps_zero: false, continuous: false,
               ..entry(Func::IsEmpty, "isempty", 1, Some(1), Existence::Never, "1 where its argument is empty (or zero), else 0",
                       "if(isempty([Override]), [Calculated], [Override])") },
    Function { continuous: false,
               ..entry(Func::IfEmpty, "ifempty", 2, Some(2), Existence::Any, "a where it is non-empty, else b",
                       "ifempty([Override], [Calculated])") },
    Function { continuous: false,
               ..entry(Func::Round, "round", 2, Some(2), Existence::First,
                       "a rounded half-even to n decimals (n from -18 to 18; -2 rounds to hundreds)",
                       "round([Price] * 1.1, 2)") },
    Function { by_name: ByName::Never, operator: Some("^"), keeps_zero: false, rounds: true,
               ..entry(Func::Pow, "^", 2, Some(2), Existence::First, "a to the power n, for a whole n from -1000 to 1000; 0 ^ 0 is 1",
                       "[Opening] * (1 + [Rate]) ^ [Years]") },
    structure(Func::IsLeaf, "isleaf", 1, 1, "1 where the element is a leaf, else 0", "if(isleaf(Month), [Amount], [Amount] / 12)"),
    structure(Func::Level, "level", 1, 1, "the element's level: 0 for a leaf, a total one more than its highest child",
              "level(Account) = 2"),
    structure(Func::IsAncestor, "isancestor", 1, 2,
              "1 where the element (by default the cell's own) is anywhere under the total, in any hierarchy, else 0",
              "if(isancestor(\"Sales Division\"), [Bonus Rate], 0)"),
    // ----- 4b.3: dates (day numbers, dates.rs) -----
    entry(Func::Days, "days", 2, Some(2), Existence::All, "the days from the first date to the second (end minus start)",
          "days(attr(Employee, \"Start Date\"), attr(Month, \"End\"))"),
    Function { keeps_zero: false,
               ..entry(Func::Overlap, "overlap", 4, Some(4), Existence::All,
                       "the days two date ranges share, both ends included: start, end, then the other range's start and end",
                       "overlap(attr(Employee, \"Start Date\"), attr(Employee, \"End Date\"), attr(Month, \"Start\"), attr(Month, \"End\"))") },
    // ----- leaves under a total (rules for totals only; compile.rs Node::Leaves) -----
    Function { keeps_zero: false, continuous: false, rounds: true, reads_leaves: true,
               ..entry(Func::AvgLeaves, "avgleaves", 1, Some(1), Existence::Never,
                       "the average of the stored leaf values under the cell: their total divided by how many hold a value (empty leaves do not count)",
                       "rule AvgRate for totals: [Avg Rate] = avgleaves([Avg Rate])") },
    Function { keeps_zero: false, continuous: false, reads_leaves: true,
               ..entry(Func::CountLeaves, "countleaves", 1, Some(1), Existence::Never, "how many stored leaf cells under the cell hold a value",
                       "rule Months for totals: [Months] = countleaves([Sales])") },
    Function { keeps_zero: false, continuous: false, reads_leaves: true,
               ..entry(Func::LastLeaf, "lastleaf", 2, Some(2), Existence::Never,
                       "the value at the last leaf (in outline order) under the cell's element of a dimension, the rest of the cell as it is",
                       "rule Closing for totals: [Closing Rate] = lastleaf([Closing Rate], Month)") },
];

/// The entry for a name as the compiled model stores it (lower case; operators as written).
pub fn by_name(name: &str) -> Option<&'static Function> {
    REGISTRY.iter().find(|f| f.name == name)
}

/// The functions a rule can call by name in this document format.
pub fn callable(fmt: u64) -> impl Iterator<Item = &'static Function> {
    REGISTRY.iter().filter(move |f| f.by_name == ByName::Always || (f.by_name == ByName::Format0 && fmt == 0))
}

/// functions.py agent_table: the functions and operators a rule can use, as list_functions answers (8b).
pub fn agent_table() -> Value {
    Value::Array(REGISTRY.iter().filter(|f| f.operator.is_some() || f.by_name != ByName::Never).map(|f| {
        let arity = match f.high {
            Some(h) if h == f.low => f.low.to_string(),
            None => format!("at least {}", f.low),
            Some(h) => format!("{} to {h}", f.low),
        };
        let mut m = json!({"name": f.name, "write": f.operator.map_or_else(|| format!("{}(...)", f.name), String::from), "arguments": arity,
                           "summary": f.summary, "example": f.example});
        if f.by_name == ByName::Format0 {
            m["format_0_only"] = json!(true);
        }
        m
    }).collect())
}

/// The table `niisa functions` prints (functions.py table()).
pub fn table() -> Value {
    Value::Array(
        REGISTRY
            .iter()
            .map(|f| {
                let by_name = match f.by_name {
                    ByName::Always => "always",
                    ByName::Format0 => "format 0",
                    ByName::Never => "never",
                };
                json!({"name": f.name, "low": f.low, "high": f.high, "existence": f.existence.name(), "summary": f.summary,
                       "example": f.example, "by_name": by_name, "operator": f.operator,
                       "keeps_zero": f.keeps_zero, "continuous": f.continuous, "rounds": f.rounds,
                       "takes_elements": f.takes_elements, "compares_elements": f.compares_elements, "reads_structure": f.reads_structure,
                       "reads_leaves": f.reads_leaves})
            })
            .collect(),
    )
}

const ONE: Q = Q { n: 1, d: 1 };

fn truth(b: bool) -> Q {
    if b {
        ONE
    } else {
        Q::ZERO
    }
}

fn truth_dec(b: bool) -> Dec {
    Dec::from_int(b as i64)
}

/// q as an i64 when it is whole and within ±limit.
fn whole_q(q: Q, limit: i64) -> Option<i64> {
    (q.d == 1 && q.n.abs() <= limit as i128).then_some(q.n as i64)
}

/// a ^ n for n >= 0 by squaring; None on overflow.
fn pow_q(a: Q, n: u32) -> Option<Q> {
    let (mut base, mut e, mut out) = (a, n, ONE);
    while e > 0 {
        if e & 1 == 1 {
            out = out.try_mul(base)?;
        }
        e >>= 1;
        if e > 0 {
            base = base.try_mul(base)?;
        }
    }
    Some(out)
}

impl Func {
    pub fn spec(self) -> &'static Function {
        REGISTRY.iter().find(|f| f.func == self).expect("every Func has an entry")
    }

    /// A function that takes elements, on their ids, in their dimension.
    pub fn eval_structure(self, dim: &crate::model::Dim, ids: &[u32]) -> i64 {
        match self {
            Func::IsLeaf => dim.is_leaf[ids[0] as usize] as i64,
            Func::Level => dim.level(ids[0]) as i64,
            Func::IsAncestor => (ids[1] != ids[0] && dim.is_under(ids[1], ids[0])) as i64,
            _ => unreachable!("{self:?} does not take elements"),
        }
    }

    /// In fixed point (exact rationals); None when the result needs the 50-digit path (overflow,
    /// or a step the exact path does not take, such as rounding to tens).
    pub fn eval_q(self, v: &[Q]) -> Option<Q> {
        let cmp = || v[0].try_cmp(v[1]);
        Some(match self {
            Func::SafeDiv => {
                if v[1].is_zero() {
                    Q::ZERO
                } else {
                    v[0].try_div(v[1])?
                }
            }
            // One part's exact share; the engine rounds a pool's parts together (docs/allocations.md).
            Func::Allocate => {
                if v[2].is_zero() {
                    Q::ZERO
                } else {
                    v[0].try_mul(v[1])?.try_div(v[2])?
                }
            }
            // Python's min and max keep the first of equal values.
            Func::Min | Func::Max => {
                let mut best = v[0];
                for &x in &v[1..] {
                    let ord = x.try_cmp(best)?;
                    if self == Func::Min && ord.is_lt() || self == Func::Max && ord.is_gt() {
                        best = x;
                    }
                }
                best
            }
            Func::Days => v[1].try_sub(v[0])?,
            Func::Overlap => {
                let end = if v[1].try_cmp(v[3])?.is_le() { v[1] } else { v[3] };
                let start = if v[0].try_cmp(v[2])?.is_ge() { v[0] } else { v[2] };
                let n = end.try_sub(start)?.try_add(Q::new(1, 1))?;
                if n.n < 0 { Q::ZERO } else { n }
            }
            Func::Abs => {
                if v[0].n < 0 {
                    v[0].neg()
                } else {
                    v[0]
                }
            }
            Func::If => {
                if v[0].is_zero() {
                    v[2]
                } else {
                    v[1]
                }
            }
            Func::Eq => truth(cmp()?.is_eq()),
            Func::Ne => truth(cmp()?.is_ne()),
            Func::Lt => truth(cmp()?.is_lt()),
            Func::Le => truth(cmp()?.is_le()),
            Func::Gt => truth(cmp()?.is_gt()),
            Func::Ge => truth(cmp()?.is_ge()),
            Func::And => truth(!v[0].is_zero() && !v[1].is_zero()),
            Func::Or => truth(!v[0].is_zero() || !v[1].is_zero()),
            Func::Not | Func::IsEmpty => truth(v[0].is_zero()),
            Func::IfEmpty => {
                if v[0].is_zero() {
                    v[1]
                } else {
                    v[0]
                }
            }
            Func::Round => match whole_q(v[1], ROUND_DIGITS) {
                None => Q::ZERO,
                Some(n) if n >= 0 => Q::scaled(v[0].try_round_scaled(n as u32)?, n as u32),
                Some(_) => return None, // to tens, hundreds: the 50-digit path
            },
            Func::Pow => match whole_q(v[1], MAX_POWER) {
                None => Q::ZERO,
                Some(0) => ONE,
                Some(n) if v[0].is_zero() => {
                    if n < 0 {
                        Q::ZERO
                    } else {
                        v[0]
                    }
                }
                Some(n) => {
                    let p = pow_q(v[0], n.unsigned_abs() as u32)?;
                    if n > 0 {
                        p
                    } else {
                        ONE.try_div(p)?
                    }
                }
            },
            Func::IsLeaf | Func::Level | Func::IsAncestor => unreachable!("evaluated by eval_structure"),
            Func::AvgLeaves | Func::CountLeaves | Func::LastLeaf => unreachable!("compiled as Leaves, evaluated by the engine"),
        })
    }

    /// In 50-digit decimal, as the reference evaluates.
    pub fn eval_dec(self, v: Vec<Dec>) -> Dec {
        let cmp = || v[0].cmp_value(&v[1]);
        match self {
            Func::SafeDiv => {
                if v[1].is_zero() {
                    Dec::zero()
                } else {
                    v[0].div(&v[1])
                }
            }
            Func::Allocate => {
                if v[2].is_zero() {
                    Dec::zero()
                } else {
                    v[0].mul(&v[1]).div(&v[2])
                }
            }
            Func::Min => v.into_iter().reduce(|a, b| if b.cmp_value(&a).is_lt() { b } else { a }).unwrap(),
            Func::Max => v.into_iter().reduce(|a, b| if b.cmp_value(&a).is_gt() { b } else { a }).unwrap(),
            Func::Abs => v[0].abs(),
            Func::Days => v[1].sub(&v[0]),
            Func::Overlap => {
                let end = if v[1].cmp_value(&v[3]).is_le() { &v[1] } else { &v[3] };
                let start = if v[0].cmp_value(&v[2]).is_ge() { &v[0] } else { &v[2] };
                let n = end.sub(start).add(&Dec::from_int(1));
                if n.cmp_value(&Dec::zero()).is_lt() { Dec::zero() } else { n }
            }
            Func::If => {
                let pick = if v[0].is_zero() { 2 } else { 1 };
                v.into_iter().nth(pick).unwrap()
            }
            Func::Eq => truth_dec(cmp().is_eq()),
            Func::Ne => truth_dec(cmp().is_ne()),
            Func::Lt => truth_dec(cmp().is_lt()),
            Func::Le => truth_dec(cmp().is_le()),
            Func::Gt => truth_dec(cmp().is_gt()),
            Func::Ge => truth_dec(cmp().is_ge()),
            Func::And => truth_dec(!v[0].is_zero() && !v[1].is_zero()),
            Func::Or => truth_dec(!v[0].is_zero() || !v[1].is_zero()),
            Func::Not | Func::IsEmpty => truth_dec(v[0].is_zero()),
            Func::IfEmpty => {
                let pick = if v[0].is_zero() { 1 } else { 0 };
                v.into_iter().nth(pick).unwrap()
            }
            Func::Round => match v[1].whole(ROUND_DIGITS) {
                None => Dec::zero(),
                Some(n) => {
                    if !v[0].is_zero() && v[0].adjusted() + 1 + n > PREC {
                        v[0].clone()
                    } else {
                        v[0].quantize_exp(-n)
                    }
                }
            },
            Func::Pow => match v[1].whole(MAX_POWER) {
                None => Dec::zero(),
                Some(0) => Dec::from_int(1),
                Some(n) if v[0].is_zero() => {
                    if n < 0 {
                        Dec::zero()
                    } else {
                        v[0].clone()
                    }
                }
                Some(n) => {
                    let exact = v[0].pow_exact(n.unsigned_abs() as u32);
                    if n > 0 {
                        exact.rounded()
                    } else {
                        Dec::from_int(1).div(&exact)
                    }
                }
            },
            Func::IsLeaf | Func::Level | Func::IsAncestor => unreachable!("evaluated by eval_structure"),
            Func::AvgLeaves | Func::CountLeaves | Func::LastLeaf => unreachable!("compiled as Leaves, evaluated by the engine"),
        }
    }
}
