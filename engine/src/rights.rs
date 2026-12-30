// SPDX-License-Identifier: AGPL-3.0-only
//! Security step 1b (docs/security-model.md; niisa_ref/grants.py element_rights): each role's
//! right on every element of a dimension, worked out from its grants, and check_rights, which
//! shows them to model admins. Step 1c: the elements a caller may see, for the call its thread
//! is running (`Viewer`): names it cannot see are refused as unknown, and search leaves them out.

use std::cell::RefCell;
use std::collections::HashMap;
use std::sync::Arc;

use serde_json::{json, Map, Value};

use crate::api::{api_err, Api, Res};
use crate::key::Key;
use crate::meta::normalise;
use crate::meta::DimMeta;
use crate::num::Q;

pub(crate) const RIGHTS: [&str; 3] = ["none", "read", "write"];

fn level(right: &Value) -> u8 {
    RIGHTS.iter().position(|r| Some(*r) == right.as_str()).unwrap_or(0) as u8
}

fn role_key(role: &str) -> String {
    normalise(&role.split_whitespace().collect::<Vec<_>>().join(" "))
}

/// One element's right for a role: its level (0 none, 1 read, 2 write), the place of the grant
/// that decides it (None: no grant reaches it) and the granted ancestor it inherits from.
#[derive(Clone, Copy, PartialEq, Debug)]
pub(crate) struct Right {
    pub level: u8,
    pub grant: Option<usize>,
    pub from: Option<u32>,
}

/// grants.py element_rights: None where the role has no grant in the dimension (not limited by
/// it). `targets(grant)` gives the elements a grant names: one element, or a subset's members.
pub(crate) fn element_rights(dim: &DimMeta, grants: &[Value], role: &str, targets: &mut dyn FnMut(&Value) -> Res<Vec<u32>>) -> Res<Option<Vec<Right>>> {
    let key = role_key(role);
    let mine: Vec<(usize, &Value)> = grants.iter().enumerate()
        .filter(|(_, g)| g.get("role").and_then(Value::as_str).is_some_and(|r| normalise(r) == key)).collect();
    let on_dim = |g: &Value| g.get("element").is_none() && g.get("subset").is_none() && g.get("attribute").is_none();
    if let Some((i, _)) = mine.iter().find(|(_, g)| on_dim(g) && g["right"] == "none") {
        // step 5a: the dimension hidden from the role
        return Ok(Some(vec![Right { level: 0, grant: Some(*i), from: None }; dim.elements.len()]));
    }
    // a read on the dimension, or an attribute right, limits no element
    let mine: Vec<(usize, &Value)> = mine.into_iter().filter(|(_, g)| g.get("element").is_some() || g.get("subset").is_some()).collect();
    if mine.is_empty() {
        return Ok(None);
    }
    let n = dim.elements.len();
    let mut direct: Vec<Option<(u8, usize)>> = vec![None; n];
    for (i, g) in mine {
        let lv = level(&g["right"]);
        for e in targets(g)? {
            let slot = &mut direct[e as usize];
            if slot.is_none_or(|(l, _)| lv > l) {
                *slot = Some((lv, i));
            }
        }
    }
    // (distance, level, grant, from) per element, parents before children
    let far = (n + 1, 0u8, None, None);
    let mut best: Vec<Option<(usize, u8, Option<usize>, Option<u32>)>> = vec![None; n];
    for start in 0..n {
        if best[start].is_some() {
            continue;
        }
        let mut stack = vec![start];
        while let Some(&e) = stack.last() {
            if best[e].is_some() {
                stack.pop();
                continue;
            }
            let el = &dim.elements[e];
            if el.deleted {
                best[e] = Some(far);
                stack.pop();
                continue;
            }
            if let Some((lv, i)) = direct[e] {
                best[e] = Some((0, lv, Some(i), None));
                stack.pop();
                continue;
            }
            let waiting: Vec<usize> = el.parents.iter().map(|(p, _)| *p as usize).filter(|&p| best[p].is_none()).collect();
            if !waiting.is_empty() {
                stack.extend(waiting);
                continue;
            }
            let mut pick = far;
            for (p, _) in &el.parents {
                let (d, lv, i, frm) = best[*p as usize].unwrap();
                if i.is_none() {
                    continue;
                }
                let cand = (d + 1, lv, i, Some(frm.unwrap_or(*p)));
                if cand.0 < pick.0 || (cand.0 == pick.0 && cand.1 > pick.1) {
                    pick = cand;
                }
            }
            best[e] = Some(pick);
            stack.pop();
        }
    }
    Ok(Some(best.into_iter().map(|b| {
        let (_, level, grant, from) = b.unwrap();
        Right { level, grant, from }
    }).collect()))
}

/// The argument the hub adds to a call for a caller whose rights come from its roles (never one
/// a client gives: the hub removes that first). The model server takes it out before the call.
pub(crate) const VIEWER_KEY: &str = "_viewer_roles";
/// And per role (as VIEWER_KEY lists them), the cubes it cannot read: such a role counts for
/// nothing in their cells.
pub(crate) const HIDDEN_KEY: &str = "_viewer_hidden_cubes";
/// Security step 4b: set by the hub with the roles when the caller is model admin.
pub(crate) const ADMIN_KEY: &str = "_viewer_admin";
/// Step 5d: set by the hub with the roles: the caller, whose private subsets it sees.
pub(crate) const PRINCIPAL_KEY: &str = "_viewer_principal";

/// Per dimension the caller is limited in (normalised name), whether it may see each element.
/// What one call's caller may see and change (grants.py Viewer). `seen`: per dimension where every
/// role is limited, whether any role may read each element (names, search, axes). `roles`: per
/// role, its level (0 none, 1 read, 2 write) per element in each dimension where it is limited.
/// A cell's right is worked out per role, then the highest across roles.
pub(crate) struct Viewer {
    pub seen: Arc<HashMap<String, Vec<bool>>>,
    pub roles: Arc<Vec<HashMap<String, Vec<u8>>>>,
    /// Security step 4b: per role, per cube (normalised name), its rights rules worked out.
    pub tables: Vec<HashMap<String, Vec<Arc<RightsTable>>>>,
    /// And per role, per cube, the cells rights rules read that it may not write (it is not a
    /// decider): the (position, element) each such reference names.
    pub deciding: Vec<HashMap<String, Vec<Deciding>>>,
    /// And per role, the cubes (normalised names) it cannot read: it counts for nothing there.
    pub hidden: Vec<Vec<String>>,
    /// Step 5a: per role, the dimensions (normalised names) a right of none hides from it.
    pub dims_hidden: Arc<Vec<std::collections::HashSet<String>>>,
    /// And per dimension (normalised name), the attributes (normalised) hidden from every role.
    pub attrs_hidden: Arc<HashMap<String, std::collections::HashSet<String>>>,
}

impl Viewer {
    pub fn hides_attribute(&self, dim: &str, attribute: &str) -> bool {
        self.attrs_hidden.get(&normalise(dim)).is_some_and(|h| h.contains(&normalise(attribute)))
    }

    /// grants.py Viewer.hides_dimension: whether every role is kept from the dimension.
    pub fn hides_dimension(&self, name: &str) -> bool {
        let key = normalise(name);
        !self.roles.is_empty() && self.dims_hidden.iter().all(|h| h.contains(&key))
    }

    /// grants.py Viewer.hides_cube: whether every role is kept from the cube by a hidden dimension of it.
    pub fn hides_cube(&self, dims: &[String]) -> bool {
        let keys: Vec<String> = dims.iter().map(|d| normalise(d)).collect();
        !self.roles.is_empty() && self.dims_hidden.iter().all(|h| keys.iter().any(|d| h.contains(d)))
    }

    /// grants.py Viewer.reads_cube: whether some role may read the cube (step 5c).
    pub fn reads_cube(&self, name: &str, dims: &[String]) -> bool {
        let key = normalise(name);
        let keys: Vec<String> = dims.iter().map(|d| normalise(d)).collect();
        self.roles.is_empty() || (0..self.roles.len()).any(|i| {
            !self.hidden.get(i).is_some_and(|h| h.contains(&key)) && !self.dims_hidden.get(i).is_some_and(|dh| keys.iter().any(|d| dh.contains(d)))
        })
    }
}

/// mcp_server.py MAINTAIN_TOOLS (security step 5b): the tools a right of maintain on a dimension
/// lets a writer use on it.
pub(crate) const MAINTAIN_TOOLS: [&str; 6] = ["add_elements", "load_dimension", "move_element", "rename", "delete_element", "set_metadata"];

/// mcp_server.py private_save (step 5d): a save_subset without a sandbox, which saves or deletes
/// the caller's own private subset.
pub(crate) fn private_save(tool: &str, args: &Map<String, Value>) -> bool {
    tool == "save_subset" && !crate::api::truthy(args.get("sandbox"))
        && (crate::api::truthy(args.get("delete")) || args.get("definition").and_then(|d| d.get("scope")).and_then(Value::as_str) == Some("private"))
}

/// mcp_server.py maintain_dimension: the dimension a call changes through a right of maintain, or
/// None when the call is not one maintain covers.
pub(crate) fn maintain_dimension(tool: &str, args: &Map<String, Value>) -> Option<String> {
    if !MAINTAIN_TOOLS.contains(&tool) {
        return None;
    }
    if tool == "rename" && args.get("kind").and_then(Value::as_str) != Some("element") {
        return None;
    }
    let given = |k: &str| args.get(k).is_some_and(|v| !v.is_null() && v != &json!("") && v != &json!(false));
    if tool == "set_metadata" && (!args.get("element").is_some_and(|e| e.as_str().is_some_and(|e| !e.is_empty())) || given("cube") || given("attribute")) {
        return None;
    }
    args.get("dimension").and_then(Value::as_str).filter(|d| !d.is_empty()).map(String::from)
}

/// Whether this call's caller is model admin (it writes deciding cells, step 4b).
pub(crate) fn is_model_admin() -> bool {
    ADMIN.with(|a| a.get())
}

/// grants.py element_level: the caller's right on element `e` of `dim` from its grants (step 5b).
pub(crate) fn element_level(dim: &DimMeta, e: u32) -> u8 {
    VIEWER.with(|v| {
        let v = v.borrow();
        let Some(m) = v.as_ref() else { return 2 };
        let key = normalise(&dim.name);
        m.roles.iter().map(|r| r.get(&key).map_or(2, |lv| lv.get(e as usize).copied().unwrap_or(2))).max().unwrap_or(2)
    })
}

/// grants.py limited_anywhere: whether some role of the caller is limited by grants in `dim`.
pub(crate) fn limited_anywhere(dim: &DimMeta) -> bool {
    VIEWER.with(|v| v.borrow().as_ref().is_some_and(|m| m.roles.iter().any(|r| r.contains_key(&normalise(&dim.name)))))
}

impl<K: Key> Api<K> {
    /// api.py maintain_check (security step 5b): a caller let in by a right of maintain changes
    /// only the elements its grants let it write.
    pub(crate) fn maintain_check(&self, tool: &str, args: &Map<String, Value>) -> Res<()> {
        let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
        let dim = &self.meta.dimensions[di];
        if tool == "load_dimension" {
            if limited_anywhere(dim) {
                return Err(crate::api::api_err(format!("load_dimension may change any element of '{}', and your roles do not give write on all of them.", dim.name), vec![],
                                               "Use add_elements, move_element, rename and delete_element on the elements you may write, or ask a model admin."));
            }
            return Ok(());
        }
        let keys: &[&str] = match tool {
            "add_elements" => &["under"],
            "move_element" => &["element", "from", "to"],
            "rename" => &["from"],
            _ => &["element"],
        };
        let given: Vec<String> = keys.iter().filter_map(|k| args.get(*k).and_then(Value::as_str).filter(|s| !s.is_empty()).map(String::from)).collect();
        if tool == "add_elements" && given.is_empty() && limited_anywhere(dim) {
            return Err(crate::api::api_err(format!("You may not add elements at the top of '{}': your roles limit you to some of its elements.", dim.name), vec![],
                                           "Add them under an element you may write (under), or ask a model admin."));
        }
        for name in given {
            let e = Self::resolve(dim, &name)?;
            if element_level(dim, e) < 2 {
                return Err(crate::api::api_err(format!("You may not change element '{}' of '{}': your roles do not give write on it.", dim.elements[e as usize].name, dim.name),
                                               vec![], "Leave it out, or ask a model admin to change the grants."));
            }
        }
        Ok(())
    }
}

/// Whether the call's caller may not see the attribute (step 5a).
pub(crate) fn hides_attribute(dim: &str, attribute: &str) -> bool {
    VIEWER.with(|v| v.borrow().as_ref().is_some_and(|m| m.hides_attribute(dim, attribute)))
}

/// grants.py hidden_alias: whether `name` names an element of `dim` only through aliases the
/// caller may not see (step 5a).
pub(crate) fn hidden_alias(dim: &DimMeta, name: &str) -> bool {
    VIEWER.with(|v| {
        let v = v.borrow();
        let Some(m) = v.as_ref().filter(|m| m.attrs_hidden.get(&normalise(&dim.name)).is_some_and(|h| !h.is_empty())) else { return false };
        let key = normalise(name);
        if dim.has_name(name) {
            return false;
        }
        let Some(&eid) = dim.attr_aliases.get(&key) else { return false };
        let attrs: Vec<&String> = dim.alias_values.get(&eid).into_iter().flatten().filter(|(_, x)| normalise(x) == key).map(|(a, _)| a).collect();
        !attrs.is_empty() && attrs.iter().all(|a| m.hides_attribute(&dim.name, a))
    })
}

/// Whether the call's caller may not see the dimension at all (step 5a).
pub(crate) fn hides_dimension(name: &str) -> bool {
    VIEWER.with(|v| v.borrow().as_ref().is_some_and(|m| m.hides_dimension(name)))
}

/// Whether the call's caller may not see the cube at all: a dimension of it hidden from every role (step 5a).
pub(crate) fn hides_cube(dims: &[String]) -> bool {
    VIEWER.with(|v| v.borrow().as_ref().is_some_and(|m| m.hides_cube(dims)))
}

/// grants.py reads_cube: whether the call's caller may read the cube (step 5c).
pub(crate) fn reads_cube(name: &str, dims: &[String]) -> bool {
    VIEWER.with(|v| v.borrow().as_ref().is_none_or(|m| m.reads_cube(name, dims)))
}

impl<K: Key> Api<K> {
    /// The names of cube c's dimensions.
    fn cube_dim_names(&self, c: usize) -> Vec<String> {
        (0..self.meta.cubes[c].dims.len()).map(|p| self.dim(c, p).name.clone()).collect()
    }

    /// api.py subset_hidden (step 5c): whether a subset's definition reads something the caller
    /// may not read: an element it cannot see, a hidden attribute, a cube it may not read, or for
    /// a data stage or a sort by value any cell it reads.
    pub(crate) fn subset_hidden(&self, di: usize, s: &crate::subsets::SubsetDef) -> bool {
        if !active() || s.standard {
            return false;
        }
        let dim = &self.meta.dimensions[di];
        if let Some(h) = &s.hierarchy {
            if [h.element, h.root].iter().flatten().any(|&e| !sees(dim, e)) {
                return true;
            }
        }
        if s.picklist.as_ref().is_some_and(|p| p.elements.iter().any(|&e| !sees(dim, e))) {
            return true;
        }
        let attr = |a: u32| dim.attributes.get(a as usize).map(|x| x.0.clone()).unwrap_or_default();
        let mut named: Vec<String> = Vec::new();
        named.extend(s.text.as_ref().and_then(|t| t.attribute).map(attr));
        named.extend(s.where_.as_ref().and_then(Value::as_object).into_iter().flat_map(|w| w.keys().cloned()));
        named.extend(s.sort.as_ref().and_then(|o| o.attribute).map(attr));
        if named.iter().any(|a| hides_attribute(&dim.name, a)) {
            return true;
        }
        let mut cells: Vec<(&str, &[i64])> = Vec::new();
        if let Some(d) = &s.data {
            cells.push((&d.cube, &d.cell));
        }
        if let Some(o) = &s.sort {
            if let (Some(c), Some(cell)) = (&o.cube, &o.cell) {
                cells.push((c, cell));
            }
        }
        cells.into_iter().any(|(cube, cell)| self.cells_hidden(di, cube, cell))
    }

    /// api.py _cells_hidden: whether the caller may not read some cell a data stage reads.
    fn cells_hidden(&self, di: usize, cube: &str, cell: &[i64]) -> bool {
        let Some(c) = self.meta.cubes.iter().position(|x| normalise(&x.name) == normalise(cube)) else { return true };
        let names = self.cube_dim_names(c);
        if hides_cube(&names) || !reads_cube(&self.meta.cubes[c].name, &names) {
            return true;
        }
        if cell.iter().enumerate().any(|(p, &e)| e >= 0 && !sees(self.dim(c, p), e as u32)) {
            return true;
        }
        let Some(rights) = self.cube_rights_of(c) else { return false };
        let Some(pos) = cell.iter().position(|&e| e < 0) else { return false };
        let mut at: Vec<u32> = cell.iter().map(|&e| e.max(0) as u32).collect();
        self.meta.dimensions[di].live().into_iter().any(|e| {
            at[pos] = e;
            rights.level(&at) < 1
        })
    }

    /// The subsets of dimension di the caller may see (step 5c): the pool, less those whose
    /// definitions read what it may not read.
    /// And less other principals' private subsets, its own under the names it gave them, before
    /// a shared subset of that name (step 5d).
    pub(crate) fn seen_subsets(&self, overlay: Option<u32>, di: usize) -> std::borrow::Cow<'_, [crate::subsets::SubsetDef]> {
        let pool = self.subset_pool(overlay, di);
        let me = principal();
        if !active() && me.is_none() {
            return std::borrow::Cow::Borrowed(pool);
        }
        let mut view: Vec<crate::subsets::SubsetDef> = Vec::new();
        let mut mine: Vec<crate::subsets::SubsetDef> = Vec::new();
        for s in pool {
            if let (Some(me), true, Some(owner)) = (&me, s.scope == "private", &s.owner) {
                if normalise(owner) == normalise(me) {
                    let mut own = s.clone();
                    own.name = crate::subsets::subset_label(s);
                    mine.push(own);
                }
                continue;
            }
            if !self.subset_hidden(di, s) {
                view.push(s.clone());
            }
        }
        view.retain(|s| !mine.iter().any(|m| normalise(&m.name) == normalise(&s.name)));
        view.extend(mine);
        std::borrow::Cow::Owned(view)
    }
}

/// The (position, element) a rights rule's reference names, and that rule (cube, rights rule of
/// the cube) in the base model.
pub(crate) type Deciding = (Vec<(usize, Vec<bool>)>, (usize, usize));

fn decides(cells: &[(usize, Vec<bool>)], coord: &[u32]) -> bool {
    cells.iter().all(|(p, inside)| inside.get(coord[*p] as usize).copied().unwrap_or(false))
}

/// grants.py why_not_written: a rights rule that keeps a cell from being written.
pub(crate) enum WhyNot {
    Rule((usize, usize), u8),
    Deciding((usize, usize)),
}

/// grants.py RightsTable: a rights rule worked out over every combination of the dimensions it
/// varies over, from the committed base; an element past the table (added since) is not lowered.
pub(crate) struct RightsTable {
    slice: Vec<(usize, Vec<bool>)>,
    depends: Vec<usize>,
    sizes: Vec<usize>,
    levels: Vec<u8>,
    /// (cube, rights rule of the cube) in the base model, for refusals that quote it (step 4c).
    pub source: (usize, usize),
}

impl RightsTable {
    /// The same table with no levels yet (rights_update gives them).
    fn like(t: &RightsTable) -> RightsTable {
        RightsTable { slice: t.slice.clone(), depends: t.depends.clone(), sizes: Vec::new(), levels: Vec::new(), source: t.source }
    }

    pub fn level(&self, coord: &[u32]) -> u8 {
        for (p, inside) in &self.slice {
            if !inside.get(coord[*p] as usize).copied().unwrap_or(false) {
                return 2;
            }
        }
        let mut i = 0usize;
        for (p, &n) in self.depends.iter().zip(&self.sizes) {
            let e = coord[*p] as usize;
            if e >= n {
                return 2;
            }
            i = i * n + e;
        }
        self.levels[i]
    }
}

/// The rights tables worked out from one base engine and compiled model, per (cube, rights rule
/// of the cube), each with the change counts of the cubes it may depend on when worked out: kept
/// while those are unchanged (data-driven-rights.md, Speed; step 4d).
/// What a set of roles' grants give in one model state (Viewer's seen, roles, dims_hidden and
/// attrs_hidden): worked out over every element of each limited dimension, so kept between calls.
/// Each part shared with the calls' Viewers, never copied.
pub(crate) struct GrantsPart {
    seen: Arc<HashMap<String, Vec<bool>>>,
    roles: Arc<Vec<HashMap<String, Vec<u8>>>>,
    dims_hidden: Arc<Vec<std::collections::HashSet<String>>>,
    attrs_hidden: Arc<HashMap<String, std::collections::HashSet<String>>>,
    /// Whether a grant names a subset: its members may follow attribute values, which plain
    /// writes change, so it is kept only outside sandboxes and only while those values stand.
    subsets: bool,
}

/// GrantsPart per set of roles, for the state `at` names: the engine, how many
/// structure commits it has had, its element count, and where the document and dimensions live.
#[derive(Default)]
pub(crate) struct GrantsCache {
    at: (u64, usize, usize, usize, usize, Option<u32>, u64),
    parts: HashMap<Vec<String>, Arc<GrantsPart>>,
}

impl GrantsCache {
    fn parts_at(&mut self, at: (u64, usize, usize, usize, usize, Option<u32>, u64), key: &[String]) -> Option<Arc<GrantsPart>> {
        if self.at != at {
            self.at = at;
            self.parts.clear();
        }
        self.parts.get(key).cloned()
    }

    fn keep(&mut self, at: (u64, usize, usize, usize, usize, Option<u32>, u64), key: Vec<String>, part: Arc<GrantsPart>) {
        if self.at != at {
            self.at = at;
            self.parts.clear();
        }
        if self.parts.len() >= 256 {
            self.parts.clear(); // many sets of roles and sandboxes: start again rather than grow
        }
        self.parts.insert(key, part);
    }
}

pub(crate) struct RightsCache {
    engine: u64,
    model: usize,
    tables: HashMap<(usize, usize), (Arc<RightsTable>, Vec<(usize, u64)>)>,
}

/// api.py _rights_levels: a rights rule's level at every combination of the elements of the
/// positions it varies over (`depends`), mixed radix, the last position fastest. The rule is
/// worked out at leaves only (deleted ones left out); a total takes the lowest level of its
/// children of non-zero weight, worked up from the leaves one position at a time (step 4d).
fn rights_levels(model: &crate::model::Model, depends: &[usize], sizes: &[usize], cube: &crate::model::Cube,
                 level: impl Fn(&[u32]) -> u8) -> Vec<u8> {
    let dims: Vec<&crate::model::Dim> = depends.iter().map(|&p| &model.dims[cube.dims[p]]).collect();
    let total: usize = sizes.iter().product();
    let stride = strides(sizes);
    let leaves = leaf_lists(&dims);
    let mut levels = vec![2u8; total];
    let mut coord = vec![0u32; cube.dims.len()];
    each(&leaves, |combo| {
        let mut i = 0;
        for (j, &e) in combo.iter().enumerate() {
            coord[depends[j]] = e;
            i += e as usize * stride[j];
        }
        levels[i] = level(&coord);
    });
    totals_pass(&dims, sizes, &stride, &leaves, &mut levels);
    levels
}

const LOG_CHANGES: usize = 64; // changes kept per cube
const LOG_CELLS: usize = 10_000; // cells listed per change, past which it is "too many"

/// The cell `k` into a change's cells per cube (None past LOG_CELLS).
pub(crate) fn log_cell(cells: &mut Vec<(usize, Option<Vec<Vec<u32>>>)>, k: &crate::api::CellKey) {
    let at = match cells.iter().position(|c| c.0 == k.0) {
        Some(i) => i,
        None => {
            cells.push((k.0, Some(Vec::new())));
            cells.len() - 1
        }
    };
    if let Some(list) = &mut cells[at].1 {
        if list.len() >= LOG_CELLS {
            cells[at].1 = None;
        } else {
            list.push(k.1.to_vec());
        }
    }
}

fn strides(sizes: &[usize]) -> Vec<usize> {
    let n = sizes.len();
    let mut stride = vec![1usize; n];
    for j in (0..n.saturating_sub(1)).rev() {
        stride[j] = stride[j + 1] * sizes[j + 1];
    }
    stride
}

fn leaf_lists(dims: &[&crate::model::Dim]) -> Vec<Vec<u32>> {
    dims.iter().map(|d| (0..d.n() as u32).filter(|&e| d.is_leaf[e as usize] && !d.deleted[e as usize]).collect()).collect()
}

/// Every combination of `lists`, in order, the last fastest.
fn each(lists: &[Vec<u32>], mut f: impl FnMut(&[u32])) {
    if lists.iter().any(|l| l.is_empty()) {
        return;
    }
    let mut at = vec![0usize; lists.len()];
    let mut combo: Vec<u32> = lists.iter().map(|l| l[0]).collect();
    loop {
        f(&combo);
        let mut j = lists.len();
        loop {
            if j == 0 {
                return;
            }
            j -= 1;
            at[j] += 1;
            if at[j] < lists[j].len() {
                combo[j] = lists[j][at[j]];
                break;
            }
            at[j] = 0;
            combo[j] = lists[j][0];
        }
    }
}

/// Each total's level: the lowest of its children of non-zero weight, one position at a time
/// (leaves at the positions after it, anything at those before).
fn totals_pass(dims: &[&crate::model::Dim], sizes: &[usize], stride: &[usize], leaves: &[Vec<u32>], levels: &mut [u8]) {
    let all: Vec<Vec<u32>> = sizes.iter().map(|&s| (0..s as u32).collect()).collect();
    totals_pass_in(dims, stride, leaves, &all, levels);
}

/// totals_pass over some elements only: per position, `leaves` (leaves) and `elements` (the
/// totals worked out, and anything their combinations take at the positions before).
fn totals_pass_in(dims: &[&crate::model::Dim], stride: &[usize], leaves: &[Vec<u32>], elements: &[Vec<u32>], levels: &mut [u8]) {
    let n = dims.len();
    for j in 0..n {
        let d = dims[j];
        let wanted: Vec<bool> = {
            let mut w = vec![false; d.n()];
            elements[j].iter().for_each(|&e| w[e as usize] = true);
            w
        };
        let order: Vec<u32> = d.topo().iter().rev().copied().filter(|&e| !d.is_leaf[e as usize] && wanted[e as usize]).collect();
        let others: Vec<Vec<u32>> = (0..n).filter(|&i| i != j)
            .map(|i| if i < j { elements[i].clone() } else { leaves[i].clone() }).collect();
        let pos: Vec<usize> = (0..n).filter(|&i| i != j).collect();
        each(&others, |combo| {
            let base: usize = combo.iter().zip(&pos).map(|(&e, &i)| e as usize * stride[i]).sum();
            for &e in &order {
                let mut m = 2u8;
                for &(c, w) in &d.children[e as usize] {
                    if w.n != 0 && !d.deleted[c as usize] {
                        m = m.min(levels[base + c as usize * stride[j]]);
                    }
                }
                levels[base + e as usize * stride[j]] = m;
            }
        });
    }
}

/// api.py _rights_reads: the cubes a rights rule's results may depend on: those it reads, those
/// the rules of those cubes read, and so on, and every attribute cube.
fn rights_reads(model: &crate::model::Model, ci: usize, k: usize) -> Vec<usize> {
    let mut seen: Vec<usize> = Vec::new();
    let mut todo: Vec<usize> = model.cubes[ci].rights[k].rule.refs.iter().map(|x| x.cube).collect();
    while let Some(c) = todo.pop() {
        if seen.contains(&c) {
            continue;
        }
        seen.push(c);
        for rule in &model.cubes[c].rules {
            todo.extend(rule.refs.iter().map(|x| x.cube));
        }
    }
    for (c, cube) in model.cubes.iter().enumerate() {
        if cube.attribute && !seen.contains(&c) {
            seen.push(c);
        }
    }
    seen.sort_unstable();
    seen
}

/// grants.py cube_levels: per role, (position, levels) for a cube's dimensions where it is
/// limited, and its rights tables on the cube.
pub(crate) struct CubeRights(Vec<(Vec<(usize, Vec<u8>)>, Vec<Arc<RightsTable>>, Vec<Deciding>)>);

impl CubeRights {
    /// grants.py cell_level: per role the lowest over its limited dimensions and rights rules,
    /// then the highest.
    pub fn level(&self, coord: &[u32]) -> u8 {
        let mut best = 0;
        for (mine, tables, deciding) in &self.0 {
            let mut low = 2;
            for (p, lv) in mine {
                let x = lv.get(coord[*p] as usize).copied().unwrap_or(2);
                if x < low {
                    low = x;
                    if low == 0 {
                        break;
                    }
                }
            }
            if low > 0 {
                for t in tables {
                    let x = t.level(coord); // a rights rule only lowers
                    if x < low {
                        low = x;
                        if low == 0 {
                            break;
                        }
                    }
                }
            }
            if low == 2 && deciding.iter().any(|(cells, _)| decides(cells, coord)) {
                low = 1; // a cell a rights rule reads: its deciders write it, the role reads it
            }
            if low > best {
                best = low;
                if best == 2 {
                    break;
                }
            }
        }
        best
    }

    /// grants.py why_not_written: for the first role whose rights rule lowers the cell below its
    /// grants, that rule and the level; else the first role kept from a cell a rights rule reads.
    pub fn why_not(&self, coord: &[u32]) -> Option<WhyNot> {
        let grant_low = |mine: &Vec<(usize, Vec<u8>)>| mine.iter().map(|(p, lv)| lv.get(coord[*p] as usize).copied().unwrap_or(2)).min().unwrap_or(2);
        for (mine, tables, _) in &self.0 {
            let low = grant_low(mine);
            if let Some(t) = tables.iter().find(|t| t.level(coord) < low) {
                return Some(WhyNot::Rule(t.source, t.level(coord)));
            }
        }
        for (mine, _, deciding) in &self.0 {
            if grant_low(mine) == 2 {
                if let Some((_, src)) = deciding.iter().find(|(cells, _)| decides(cells, coord)) {
                    return Some(WhyNot::Deciding(*src));
                }
            }
        }
        None
    }
}

/// A cube's rights for this call's caller; None when some role is limited in none of the cube's
/// dimensions (it may write every cell) or nothing is limited.
pub(crate) fn cube_rights(cube: &str, dims: &[&DimMeta]) -> Option<CubeRights> {
    VIEWER.with(|v| {
        let v = v.borrow();
        let v = v.as_ref()?;
        let key = normalise(cube);
        let mut out = Vec::new();
        for (i, ((r, t), dc)) in v.roles.iter().zip(&v.tables).zip(&v.deciding).enumerate() {
            if v.hidden.get(i).is_some_and(|h| h.contains(&key)) {
                continue; // this role cannot read the cube: it gives no cell there
            }
            let mine: Vec<(usize, Vec<u8>)> = dims.iter().enumerate().filter_map(|(p, d)| r.get(&normalise(&d.name)).map(|lv| (p, lv.clone()))).collect();
            let tables = t.get(&key).cloned().unwrap_or_default();
            let deciding = dc.get(&key).cloned().unwrap_or_default();
            if mine.is_empty() && tables.is_empty() && deciding.is_empty() {
                return None;
            }
            out.push((mine, tables, deciding));
        }
        Some(CubeRights(out))
    })
}

thread_local! {
    static ROLES: RefCell<Option<Vec<String>>> = const { RefCell::new(None) };
    static HIDDEN: RefCell<Vec<Vec<String>>> = const { RefCell::new(Vec::new()) };
    static VIEWER: RefCell<Option<Viewer>> = const { RefCell::new(None) };
    static ADMIN: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    static PRINCIPAL: RefCell<Option<String>> = const { RefCell::new(None) };
    /// Step 5d: save_private's own subset key, past the reserved-name check.
    pub(crate) static PRIVATE_SAVE: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

/// Whether a structure change is to another principal's private subset (security review, Dec
/// 28): activity, diffs and refreshes count it, never show or search it.
pub(crate) fn private_hidden(op: &Value) -> bool {
    let Some(me) = principal() else { return false };
    let Some(subset) = op.get("subset").and_then(Value::as_str) else { return false };
    let key = normalise(subset);
    key.starts_with(&normalise(crate::subsets::PRIVATE_PREFIX)) && !key.starts_with(&normalise(&crate::subsets::private_key(&me, "")))
}

/// grants.py PRINCIPAL: the caller of this call when its private subsets are its own (None: every
/// subset is seen).
pub(crate) fn principal() -> Option<String> {
    PRINCIPAL.with(|p| p.borrow().clone())
}

/// Clears what `set_roles` or `enter` set, when the call ends (a panic included).
pub(crate) struct Clear(bool);

impl Drop for Clear {
    fn drop(&mut self) {
        if self.0 {
            ROLES.with(|r| *r.borrow_mut() = None);
            HIDDEN.with(|h| h.borrow_mut().clear());
            ADMIN.with(|a| a.set(false));
            PRINCIPAL.with(|p| *p.borrow_mut() = None);
        } else {
            VIEWER.with(|v| *v.borrow_mut() = None);
        }
    }
}

/// Takes the hub's roles out of a call's arguments and holds them for the call.
pub(crate) fn take_roles(args: &mut Map<String, Value>) -> Clear {
    let roles = args.shift_remove(VIEWER_KEY).and_then(|v| v.as_array().map(|a| a.iter().filter_map(|r| r.as_str().map(String::from)).collect()));
    ROLES.with(|r| *r.borrow_mut() = roles);
    let hidden: Vec<Vec<String>> = args.shift_remove(HIDDEN_KEY).and_then(|v| v.as_array().cloned()).unwrap_or_default().iter()
        .map(|h| h.as_array().map(|a| a.iter().filter_map(|c| c.as_str().map(normalise)).collect()).unwrap_or_default()).collect();
    HIDDEN.with(|h| *h.borrow_mut() = hidden);
    let admin = args.shift_remove(ADMIN_KEY).is_some_and(|v| v == json!(true));
    ADMIN.with(|a| a.set(admin));
    let principal = args.shift_remove(PRINCIPAL_KEY).and_then(|v| v.as_str().map(String::from));
    PRINCIPAL.with(|p| *p.borrow_mut() = principal);
    Clear(true)
}

/// The roles of the call this thread runs, when they limit it.
pub(crate) fn roles() -> Option<Vec<String>> {
    ROLES.with(|r| r.borrow().clone())
}

/// What the caller may see, for the rest of one tool call.
pub(crate) fn enter(viewer: Option<Viewer>) -> Clear {
    VIEWER.with(|v| *v.borrow_mut() = viewer);
    Clear(false)
}

/// api.py _label_hidden: whether a structure change, or its label, names an element of a
/// dimension the caller is limited in and cannot see.
pub(crate) fn label_hidden(meta: &crate::meta::Meta, label: &serde_json::Value) -> bool {
    use serde_json::Value;
    let key = |n: &str| crate::meta::normalise(n);
    let Some(d) = label["dimension"].as_str().and_then(|n| meta.dimensions.iter().find(|x| key(&x.name) == key(n))) else { return false };
    if !limited(d) {
        return false;
    }
    fn names<'a>(v: &'a Value, out: &mut Vec<&'a str>) {
        match v {
            Value::String(s) => out.push(s),
            Value::Array(a) => a.iter().for_each(|x| names(x, out)),
            Value::Object(m) => m.values().for_each(|x| names(x, out)),
            _ => {}
        }
    }
    let mut found = Vec::new();
    for (k, v) in label.as_object().into_iter().flatten() {
        if k != "dimension" && k != "op" {
            names(v, &mut found);
        }
    }
    found.iter().any(|n| d.find(n).is_some_and(|e| !sees(d, e)))
}

/// Whether anything limits this call's caller.
pub(crate) fn active() -> bool {
    VIEWER.with(|v| v.borrow().is_some())
}

/// Whether the caller may see element `e` of `dim`.
pub(crate) fn sees(dim: &DimMeta, e: u32) -> bool {
    VIEWER.with(|v| v.borrow().as_ref().and_then(|m| m.seen.get(&normalise(&dim.name))).is_none_or(|seen| seen.get(e as usize).copied().unwrap_or(true)))
}

/// Whether the caller is limited in `dim` at all.
pub(crate) fn limited(dim: &DimMeta) -> bool {
    VIEWER.with(|v| v.borrow().as_ref().is_some_and(|m| m.seen.contains_key(&normalise(&dim.name))))
}

/// The caller's readable flags for `dim`, once, for a loop over many cells (None: not limited).
pub(crate) fn seen_of(dim: &DimMeta) -> Option<Vec<bool>> {
    VIEWER.with(|v| v.borrow().as_ref().and_then(|m| m.seen.get(&normalise(&dim.name)).cloned()))
}

/// grants.py first_seen: the first live element the caller can see (0 when none).
pub(crate) fn first_seen(dim: &DimMeta) -> u32 {
    dim.elements.iter().enumerate().find(|(i, e)| !e.deleted && sees(dim, *i as u32)).map(|(i, _)| i as u32).unwrap_or(0)
}

fn times(a: Q, b: Q) -> Q {
    a.try_mul(b).unwrap_or(b)
}

/// grants.py seen_parents: element `e`'s nearest readable ancestors, through hidden ones, each
/// with the weight `e` adds into it (the product along the path).
pub(crate) fn seen_parents(dim: &DimMeta, e: u32) -> Vec<(u32, Q)> {
    fn up(dim: &DimMeta, e: u32, w: Q, out: &mut Vec<(u32, Q)>) {
        for &(p, pw) in &dim.elements[e as usize].parents {
            if dim.elements[p as usize].deleted {
                continue;
            }
            if sees(dim, p) {
                out.push((p, times(w, pw)));
            } else {
                up(dim, p, times(w, pw), out);
            }
        }
    }
    let mut out = Vec::new();
    up(dim, e, Q::new(1, 1), &mut out);
    out
}

/// grants.py seen_outline: a hierarchy as the caller sees it, as (depth, element, weight): a hidden
/// element is left out and its children take its place, their weights multiplied through it;
/// under a hidden root its readable tops stand at depth 0.
pub(crate) fn seen_outline(dim: &DimMeta, root: u32) -> Vec<(usize, u32, Q)> {
    fn walk(dim: &DimMeta, e: u32, depth: usize, w: Q, out: &mut Vec<(usize, u32, Q)>) {
        if !sees(dim, e) {
            for &(c, cw) in &dim.elements[e as usize].children {
                walk(dim, c, depth, if depth > 0 { times(w, cw) } else { Q::new(1, 1) }, out);
            }
            return;
        }
        out.push((depth, e, w));
        for &(c, cw) in &dim.elements[e as usize].children {
            walk(dim, c, depth + 1, cw, out);
        }
    }
    let mut out = Vec::new();
    walk(dim, root, 0, Q::new(1, 1), &mut out);
    out
}

/// api.py _seen_outlines: describe_model's outlines as a limited caller sees them. A hierarchy
/// whose top is hidden is not named; each of its readable tops gives an outline of its own.
pub(crate) fn seen_outlines(dim: &DimMeta, tops: &[(String, u32)]) -> Map<String, Value> {
    let text = |depth: usize, e: u32, w: Q| format!("{}{}{}", "  ".repeat(depth), crate::meta::weight_mark(w), dim.elements[e as usize].name);
    let mut out: Vec<(String, Vec<String>)> = Vec::new();
    for (h, root) in tops {
        let lines = seen_outline(dim, *root);
        if sees(dim, *root) {
            out.push((h.clone(), lines.into_iter().map(|(d, e, w)| text(d, e, w)).collect()));
            continue;
        }
        let mut current: Option<usize> = None;
        for (depth, e, w) in lines {
            if depth == 0 {
                let name = &dim.elements[e as usize].name;
                current = Some(match out.iter().position(|(k, _)| k == name) {
                    Some(i) => i,
                    None => {
                        out.push((name.clone(), Vec::new()));
                        out.len() - 1
                    }
                });
            }
            if let Some(i) = current {
                out[i].1.push(text(depth, e, w));
            }
        }
    }
    out.into_iter().map(|(k, v)| (k, json!(v))).collect()
}

impl<K: Key> Api<K> {
    /// A dimension's grants in the base or a sandbox's document.
    fn grants_of(&self, doc: &Value, dim: &DimMeta) -> Vec<Value> {
        doc["dimensions"].as_array().into_iter().flatten()
            .find(|d| d.get("name").and_then(Value::as_str).is_some_and(|n| normalise(n) == normalise(&dim.name)))
            .and_then(|d| d.get("grants")).and_then(Value::as_array).cloned().unwrap_or_default()
    }

    /// grants.py viewer: for the call's roles, per dimension where every role is limited, the
    /// elements any of them may read. None when the call has no roles or none limits it.
    pub(crate) fn viewer(&self, sandbox: Option<&Value>) -> Res<Option<Viewer>> {
        let Some(roles) = roles() else { return Ok(None) };
        let sid = sandbox.filter(|s| crate::api::truthy(Some(s))).map(crate::api::as_str);
        let null = Value::Null;
        let owned;
        // The base's document as it is; a sandbox's only when it changes the structure
        // (and its elements: the base's, so one the base added since the sandbox opened is judged too).
        let (doc, overlay, meta): (&Value, Option<u32>, &crate::meta::Meta) = match &sid {
            Some(s) => match self.sandbox_index(s) {
                Ok(si) if self.sandboxes[si].structure.is_empty() => (self.source.as_ref().unwrap_or(&null), self.overlay_of(sandbox)?, self.base_meta()),
                Ok(si) => {
                    owned = self.sandbox_document(si)?;
                    (&owned, self.overlay_of(sandbox)?, &self.meta)
                }
                Err(_) => return Ok(None), // the call refuses the sandbox itself
            },
            None => (self.source.as_ref().unwrap_or(&null), None, self.base_meta()),
        };
        // A sandbox that changes the structure is worked out each call: its document is its own.
        let cacheable = !matches!(&sid, Some(s) if self.sandbox_index(s).is_ok_and(|si| !self.sandboxes[si].structure.is_empty()));
        // Kept across data commits: grants, subsets and elements change only by structure commits,
        // each in structure_history, or with a new engine.
        let elements: usize = meta.dimensions.iter().map(|d| d.elements.len()).sum();
        // and attribute values, which subsets may follow, by the attribute cubes' changes
        let attr_changes: u64 = self.engine.model.cubes.iter().enumerate().filter(|(_, c)| c.name.starts_with("#_"))
            .map(|(i, _)| self.cube_changes.get(i).copied().unwrap_or(0)).sum();
        let at = (self.engine.id, self.structure_history.len(), elements, doc as *const Value as usize, meta as *const crate::meta::Meta as usize, self.entered, attr_changes);
        // In a sandbox, kept rights serve only when no grant names a subset (else its own values count).
        let kept = cacheable.then(|| self.grants_cache.lock().unwrap().parts_at(at, &roles)).flatten().filter(|p| sid.is_none() || !p.subsets);
        let part = match kept {
            Some(p) => p,
            None => {
                let p = Arc::new(self.grants_part(&roles, doc, overlay, meta)?);
                if cacheable && (sid.is_none() || !p.subsets) {
                    self.grants_cache.lock().unwrap().keep(at, roles.clone(), p.clone());
                }
                p
            }
        };
        let (seen_all, per_role, dims_hidden, attrs_hidden) = (part.seen.clone(), part.roles.clone(), part.dims_hidden.clone(), part.attrs_hidden.clone());
        let tables: Vec<HashMap<String, Vec<Arc<RightsTable>>>> = roles.iter().map(|r| self.rights_tables_for(r)).collect();
        let admin = ADMIN.with(|a| a.get());
        let deciding: Vec<HashMap<String, Vec<Deciding>>> = roles.iter().map(|r| if admin { HashMap::new() } else { self.deciding_for(r) }).collect();
        let mut hidden = HIDDEN.with(|h| h.borrow().clone());
        hidden.resize(roles.len(), Vec::new());
        // A role limited nowhere (and kept from no cube) may see and write everything.
        if roles.is_empty() || per_role.iter().zip(&tables).zip(&deciding).zip(&hidden).any(|(((r, t), d), h)| r.is_empty() && t.is_empty() && d.is_empty() && h.is_empty()) {
            return Ok(None);
        }
        Ok(Some(Viewer { seen: seen_all, roles: per_role, tables, deciding, hidden, dims_hidden, attrs_hidden }))
    }

    /// What the roles' grants give per element, in the document and dimensions given (viewer).
    fn grants_part(&self, roles: &[String], doc: &Value, overlay: Option<u32>, meta: &crate::meta::Meta) -> Res<GrantsPart> {
        let mut seen_all: HashMap<String, Vec<bool>> = HashMap::new();
        let mut per_role: Vec<HashMap<String, Vec<u8>>> = vec![HashMap::new(); roles.len()];
        let mut dims_hidden: Vec<std::collections::HashSet<String>> = vec![Default::default(); roles.len()];
        let mut attrs_hidden: HashMap<String, std::collections::HashSet<String>> = HashMap::new();
        let mut subsets = false;
        for (di, dim) in meta.dimensions.iter().enumerate().filter(|(_, d)| !d.deleted) {
            let grants = self.grants_of(doc, dim);
            if grants.is_empty() {
                continue;
            }
            subsets |= grants.iter().any(|g| g.get("subset").is_some());
            let pool = self.subset_pool(overlay, di);
            let mut targets = |g: &Value| -> Res<Vec<u32>> {
                if let Some(e) = g.get("element") {
                    return Ok(dim.find(&crate::compile::py_str_pub(e)).into_iter().collect());
                }
                let name = normalise(&crate::compile::py_str_pub(&g["subset"]));
                match pool.iter().find(|s| normalise(&s.name) == name) {
                    Some(s) => self.subset_members(di, s, overlay),
                    None => Ok(Vec::new()),
                }
            };
            let key = normalise(&dim.name);
            let (mut any_seen, mut every) = (vec![false; dim.elements.len()], true);
            for (i, role) in roles.iter().enumerate() {
                let rk = role_key(role);
                if grants.iter().any(|g| g.get("element").is_none() && g.get("subset").is_none() && g.get("attribute").is_none() && g["right"] == "none"
                                         && g.get("role").and_then(Value::as_str).is_some_and(|r| normalise(r) == rk)) {
                    dims_hidden[i].insert(key.clone());
                }
                match element_rights(dim, &grants, role, &mut targets)? {
                    None => every = false, // this role is not limited here
                    Some(rights) => {
                        for (e, r) in rights.iter().enumerate() {
                            any_seen[e] |= r.level >= 1;
                        }
                        per_role[i].insert(key.clone(), rights.iter().map(|r| r.level).collect());
                    }
                }
            }
            if every {
                seen_all.insert(key.clone(), any_seen);
            }
            // step 5a: attributes hidden from a role; its cells of the attribute cube give nothing there
            let mine_hidden: Vec<std::collections::HashSet<String>> = roles.iter().map(|role| {
                let rk = role_key(role);
                grants.iter().filter(|g| g.get("role").and_then(Value::as_str).is_some_and(|r| normalise(r) == rk) && g["right"] == "none")
                    .filter_map(|g| g.get("attribute").map(|a| normalise(&crate::compile::py_str_pub(a)))).collect()
            }).collect();
            if mine_hidden.iter().any(|h| !h.is_empty()) {
                let common: std::collections::HashSet<String> = mine_hidden[0].iter().filter(|a| mine_hidden.iter().all(|h| h.contains(*a))).cloned().collect();
                if !common.is_empty() {
                    attrs_hidden.insert(key.clone(), common);
                }
                let aname = normalise(&crate::meta::attribute_dimension_name(&dim.name));
                if let Some(ad) = meta.dimensions.iter().find(|d| normalise(&d.name) == aname && !d.deleted) {
                    let mut a_seen = vec![false; ad.elements.len()];
                    for (i, h) in mine_hidden.iter().enumerate().filter(|(_, h)| !h.is_empty()) {
                        let lv: Vec<u8> = ad.elements.iter().map(|e| if h.contains(&normalise(&e.name)) { 0 } else { 2 }).collect();
                        for (e, x) in lv.iter().enumerate() {
                            a_seen[e] |= *x >= 1;
                        }
                        per_role[i].insert(aname.clone(), lv);
                    }
                    if mine_hidden.iter().all(|h| !h.is_empty()) {
                        seen_all.insert(aname, a_seen);
                    }
                }
            }
        }
        Ok(GrantsPart { seen: Arc::new(seen_all), roles: Arc::new(per_role), dims_hidden: Arc::new(dims_hidden), attrs_hidden: Arc::new(attrs_hidden), subsets })
    }

    /// api.py _deciding_for: the cells the base's rights rules read, per cube, as the (position,
    /// element) each reference names, for the rules whose deciders do not include the role.
    fn deciding_for(&self, role: &str) -> HashMap<String, Vec<Deciding>> {
        let model = &self.engine.model;
        let key = role_key(role);
        let mut out: HashMap<String, Vec<Deciding>> = HashMap::new();
        for (ci, cube) in model.cubes.iter().enumerate() {
            for (k, r) in cube.rights.iter().enumerate() {
                if r.deciders.iter().any(|d| role_key(d) == key) {
                    continue;
                }
                // api.py _deciding_for: per position a reference names, that element and everything
                // under it; and where a rule calculates such cells, the cells that rule reads.
                // (reference, the elements the cell reading it is limited to, per position)
                let mut seen: std::collections::HashSet<(usize, usize, Vec<(usize, Vec<bool>)>)> = std::collections::HashSet::new();
                let mut todo: Vec<(&crate::model::RefDef, Vec<(usize, Vec<bool>)>)> = r.rule.refs.iter().map(|x| (x, Vec::new())).collect();
                while let Some((x, outer)) = todo.pop() {
                    let xc = &model.cubes[x.cube];
                    let looked_up = |p: usize| x.lookups.iter().any(|l| l.0 == p);
                    let mut cells: Vec<(usize, Vec<bool>)> = x.overrides.iter().copied().filter(|(p, _)| !looked_up(*p))
                        .map(|(p, e)| {
                            let d = &model.dims[xc.dims[p]];
                            (p, (0..d.n() as u32).map(|y| d.is_under(y, e)).collect())
                        }).collect();
                    let own: Vec<(usize, usize)> = (0..xc.dims.len()).filter(|p| !x.overrides.iter().any(|o| o.0 == *p)).map(|p| (p, p)).collect();
                    for &(rp, cp) in if x.same_cube { &own } else { &x.shared } {
                        // a position the reference shares with the cell reading it
                        if let Some((_, inside)) = outer.iter().find(|o| o.0 == cp) {
                            if !looked_up(rp) && !cells.iter().any(|c| c.0 == rp) {
                                cells.push((rp, inside.clone()));
                            }
                        }
                    }
                    cells.sort_by_key(|c| c.0);
                    let list = out.entry(normalise(&xc.name)).or_default();
                    if !list.iter().any(|(c, _)| *c == cells) {
                        list.push((cells.clone(), (ci, k)));
                    }
                    for (i, rule) in xc.rules.iter().enumerate() {
                        if seen.contains(&(x.cube, i, cells.clone())) {
                            continue;
                        }
                        let covers = rule.target.iter().enumerate().all(|(p, t)| match (t, cells.iter().find(|c| c.0 == p)) {
                            (Some(t), Some((_, inside))) => t.iter().zip(inside).any(|(a, b)| *a && *b),
                            _ => true,
                        });
                        if covers {
                            seen.insert((x.cube, i, cells.clone()));
                            todo.extend(rule.refs.iter().map(|y| (y, cells.clone())));
                        }
                    }
                }
            }
        }
        out
    }

    /// api.py note_cells_changed: cells of these cubes changed in the base (None: too many to
    /// list).
    pub(crate) fn note_cells_changed(&mut self, cells: Vec<(usize, Option<Vec<Vec<u32>>>)>) {
        for (c, keys) in cells {
            if self.cube_changes.len() <= c {
                self.cube_changes.resize(c + 1, 0);
                self.cube_log.resize_with(c + 1, Default::default);
            }
            self.cube_changes[c] += 1;
            let log = &mut self.cube_log[c];
            log.push_back((self.cube_changes[c], keys));
            while log.len() > LOG_CHANGES {
                log.pop_front();
            }
        }
    }

    /// api.py _rights_update: a rights table's levels after cells of the cubes it reads changed,
    /// working out again only the leaf combinations that read them, then the totals; None where
    /// that cannot be told (a cube reached through rules, lookups, text or attribute reads, or a
    /// change whose cells are not listed): worked out in full.
    fn rights_update(&self, ci: usize, k: usize, old: &RightsTable, at: &[(usize, u64)]) -> Option<Vec<u8>> {
        let model = &self.engine.model;
        let cube = &model.cubes[ci];
        let r = &cube.rights[k];
        let refs = &r.rule.refs;
        if refs.iter().any(|x| !x.lookups.is_empty() || x.text || x.held != 0 || x.attr || !model.cubes[x.cube].rules.is_empty()) {
            return None;
        }
        let mut cells: Vec<(usize, &Vec<u32>)> = Vec::new();
        for &(c, was) in at {
            let now = self.cube_changes.get(c).copied().unwrap_or(0);
            if now == was {
                continue;
            }
            if !refs.iter().any(|x| x.cube == c) {
                return None; // an attribute cube, or one read through rules
            }
            let log = self.cube_log.get(c)?;
            for n in was + 1..=now {
                let keys = log.iter().find(|e| e.0 == n)?.1.as_ref()?;
                cells.extend(keys.iter().map(|key| (c, key)));
            }
        }
        let n = r.depends.len();
        let dims: Vec<&crate::model::Dim> = r.depends.iter().map(|&p| &model.dims[cube.dims[p]]).collect();
        let sizes = &old.sizes;
        let total: usize = sizes.iter().product();
        let stride = strides(sizes);
        let leaves = leaf_lists(&dims);
        let mut todo: std::collections::HashSet<usize> = std::collections::HashSet::new();
        for (c, key) in cells {
            for x in refs.iter().filter(|x| x.cube == c) {
                let xc = &model.cubes[c];
                if !x.overrides.iter().all(|&(p, e)| model.dims[xc.dims[p]].is_under(key[p], e)) {
                    continue; // the reference never reads this cell
                }
                let own: Vec<(usize, usize)> = (0..xc.dims.len()).filter(|p| !x.overrides.iter().any(|o| o.0 == *p)).map(|p| (p, p)).collect();
                let pairs = if x.same_cube { &own } else { &x.shared };
                let lists: Vec<Vec<u32>> = (0..n).map(|j| match pairs.iter().find(|pr| pr.1 == r.depends[j]) {
                    Some(&(rp, _)) => {
                        let e = key[rp];
                        if (e as usize) < dims[j].n() && dims[j].is_leaf[e as usize] && !dims[j].deleted[e as usize] { vec![e] } else { vec![] }
                    }
                    None => leaves[j].clone(),
                }).collect();
                each(&lists, |combo| {
                    todo.insert(combo.iter().zip(&stride).map(|(&e, &s)| e as usize * s).sum());
                });
                if todo.len() > total / 4 + 1 {
                    return None; // as quick worked out in full
                }
            }
        }
        let mut levels = old.levels.clone();
        let mut coord = vec![0u32; cube.dims.len()];
        // per position, the changed leaves, and the totals above them
        let mut changed: Vec<Vec<bool>> = dims.iter().map(|d| vec![false; d.n()]).collect();
        for i in todo {
            let mut rest = i;
            for j in (0..n).rev() {
                let e = (rest % sizes[j]) as u32;
                coord[r.depends[j]] = e;
                changed[j][e as usize] = true;
                rest /= sizes[j];
            }
            levels[i] = self.engine.rights_level(ci, k, &coord);
        }
        let changed_leaves: Vec<Vec<u32>> = changed.iter().map(|c| (0..c.len() as u32).filter(|&e| c[e as usize]).collect()).collect();
        let above: Vec<Vec<u32>> = (0..n).map(|j| {
            let d = dims[j];
            (0..d.n() as u32).filter(|&t| changed[j][t as usize] || (!d.is_leaf[t as usize] && changed_leaves[j].iter().any(|&e| d.is_under(e, t)))).collect()
        }).collect();
        totals_pass_in(&dims, &stride, &changed_leaves, &above, &mut levels);
        Some(levels)
    }

    /// grants.py _rights_tables_for: a role's rights rules worked out from the committed base,
    /// never a sandbox's (data-driven-rights.md), per cube; each kept until cells of a cube it
    /// may depend on change in the base, or the model changes (step 4d).
    fn rights_tables_for(&self, role: &str) -> HashMap<String, Vec<Arc<RightsTable>>> {
        let model = &self.engine.model;
        let mut out: HashMap<String, Vec<Arc<RightsTable>>> = HashMap::new();
        if model.cubes.iter().all(|c| c.rights.is_empty()) {
            return out;
        }
        let key = role_key(role);
        let mut cache = self.rights_cache.lock().unwrap();
        let at = (self.engine.id, model as *const _ as usize);
        if cache.as_ref().is_none_or(|c| (c.engine, c.model) != at) {
            *cache = Some(RightsCache { engine: at.0, model: at.1, tables: HashMap::new() });
        }
        let cache = cache.as_mut().unwrap();
        let changes = |c: usize| self.cube_changes.get(c).copied().unwrap_or(0);
        for (ci, cube) in model.cubes.iter().enumerate() {
            for (k, r) in cube.rights.iter().enumerate() {
                if role_key(&r.role) != key {
                    continue;
                }
                if let Some((old, at)) = cache.tables.get(&(ci, k)).filter(|(_, at)| at.iter().any(|&(c, n)| changes(c) != n)) {
                    let t = std::time::Instant::now();
                    let updated = self.rights_update(ci, k, old, at);
                    crate::log::event(crate::log::Level::Debug, "rights_table", json!({"cube": cube.name, "rule": k, "how": if updated.is_some() { "partial" } else { "full" },
                                                                                        "partial_us": t.elapsed().as_micros() as u64}));
                    match updated {
                        Some(levels) => {
                            if std::env::var_os("NIISA_CHECK_RIGHTS").is_some() {
                                let full = rights_levels(model, &r.depends, &old.sizes, cube, |coord| self.engine.rights_level(ci, k, coord));
                                assert!(full == levels, "NIISA_CHECK_RIGHTS: rights rule {k} of cube {ci}: the partial update differs from the full one");
                            }
                            let table = Arc::new(RightsTable { levels, sizes: old.sizes.clone(), ..RightsTable::like(old) });
                            let at = at.iter().map(|&(c, _)| (c, changes(c))).collect();
                            cache.tables.insert((ci, k), (table, at));
                        }
                        None => {
                            cache.tables.remove(&(ci, k));
                        }
                    }
                }
                let (table, _) = cache.tables.entry((ci, k)).or_insert_with(|| {
                    let t = std::time::Instant::now();
                    let sizes: Vec<usize> = r.depends.iter().map(|&p| model.dims[cube.dims[p]].n()).collect();
                    let levels = rights_levels(model, &r.depends, &sizes, cube, |coord| self.engine.rights_level(ci, k, coord));
                    crate::log::event(crate::log::Level::Debug, "rights_table", json!({"cube": cube.name, "rule": k, "how": "built",
                                                                                        "combinations": levels.len(), "us": t.elapsed().as_micros() as u64}));
                    let at = rights_reads(model, ci, k).into_iter().map(|c| (c, changes(c))).collect();
                    (Arc::new(RightsTable { slice: r.slice.clone(), depends: r.depends.clone(), sizes, levels, source: (ci, k) }), at)
                });
                out.entry(normalise(&cube.name)).or_default().push(table.clone());
            }
        }
        out
    }

    /// api.py check_rights.
    /// The Explorer's grid shaded by a role's right (Security tab): for each cell of a cube's rows
    /// by columns, the right the call's roles (VIEWER_KEY, as the hub gives one role) have on it:
    /// 2 write, 1 read only, 0 none, as CubeRights::level works it out for that role's calls;
    /// `cap` lowers it to the role's right on the cube (its access grants).
    pub fn rights_grid(&self, args: &Map<String, Value>) -> Res<Value> {
        let mut args = args.clone();
        let _roles = take_roles(&mut args);
        let viewer = self.viewer(None)?;
        let _seen = enter(viewer);
        let ci = self.cube(args.get("cube").unwrap_or(&Value::Null))?;
        let dims: Vec<&DimMeta> = self.meta.cubes[ci].dims.iter().map(|&d| &self.meta.dimensions[d]).collect();
        let axis = |key: &str| -> Res<(usize, Vec<(String, u32)>)> {
            let a = args.get(key).and_then(Value::as_object).ok_or_else(|| api_err(format!("Give {key} as {{dimension, elements}}."), vec![key.into()], "Name a dimension of the cube and its elements."))?;
            let dim = a.get("dimension").and_then(Value::as_str).unwrap_or_default();
            let p = dims.iter().position(|d| normalise(&d.name) == normalise(dim))
                .ok_or_else(|| api_err(format!("Cube '{}' has no dimension '{dim}'.", self.meta.cubes[ci].name), dims.iter().map(|d| d.name.clone()).collect(), "Use one of the cube's dimensions."))?;
            let names = a.get("elements").and_then(Value::as_array).cloned().unwrap_or_default();
            if names.len() > 200 {
                return Err(api_err("Give at most 200 elements on an axis.".to_string(), vec![], "Show fewer elements."));
            }
            let found = names.iter().filter_map(|n| n.as_str()).filter_map(|n| dims[p].find(n).filter(|&e| !dims[p].elements[e as usize].deleted).map(|e| (dims[p].elements[e as usize].name.clone(), e))).collect();
            Ok((p, found))
        };
        let (pr, rows) = axis("rows")?;
        let (pc, cols) = axis("columns")?;
        if pr == pc {
            return Err(api_err("Rows and columns need two different dimensions.".to_string(), vec![], "Pick another dimension for the columns."));
        }
        let slice = args.get("slice").and_then(Value::as_object).cloned().unwrap_or_default();
        let mut coord = vec![0u32; dims.len()];
        let mut fixed = Map::new();
        for (p, d) in dims.iter().enumerate() {
            if p == pr || p == pc {
                continue;
            }
            let given = slice.iter().find(|(k, _)| normalise(k) == normalise(&d.name)).and_then(|(_, v)| v.as_str().map(String::from));
            // given, else its single top element, else its first element (the answer names it)
            let name = given.or_else(|| Self::default_name(d)).or_else(|| d.elements.iter().find(|x| !x.deleted).map(|x| x.name.clone()))
                .ok_or_else(|| api_err(format!("Dimension '{}' has no elements.", d.name), vec![], "Add elements to it."))?;
            coord[p] = d.find(&name).ok_or_else(|| api_err(format!("'{name}' is not an element of dimension '{}'.", d.name), vec![], "Name one of its elements."))?;
            fixed.insert(d.name.clone(), json!(d.elements[coord[p] as usize].name));
        }
        let cap = args.get("cap").and_then(Value::as_u64).unwrap_or(2).min(2) as u8;
        let rights = cube_rights(&self.meta.cubes[ci].name, &dims);
        let levels: Vec<Vec<u8>> = rows.iter().map(|(_, r)| {
            cols.iter().map(|(_, c)| {
                coord[pr] = *r;
                coord[pc] = *c;
                rights.as_ref().map_or(2, |cr| cr.level(&coord)).min(cap)
            }).collect()
        }).collect();
        Ok(json!({"cube": self.meta.cubes[ci].name, "rows": {"dimension": dims[pr].name, "elements": rows.iter().map(|x| &x.0).collect::<Vec<_>>()},
                  "columns": {"dimension": dims[pc].name, "elements": cols.iter().map(|x| &x.0).collect::<Vec<_>>()}, "slice": fixed, "levels": levels}))
    }

    pub fn check_rights(&self, args: &Map<String, Value>) -> Res<Value> {
        let sandbox = args.get("sandbox").filter(|s| crate::api::truthy(Some(s))).map(crate::api::as_str);
        let overlay = self.overlay_of(args.get("sandbox"))?;
        let di = self.dimension_index(args.get("dimension").unwrap_or(&Value::Null))?;
        let roles = match args.get("roles").and_then(Value::as_array) {
            Some(r) if !r.is_empty() && r.iter().all(|x| x.as_str().is_some_and(|s| !s.trim().is_empty())) => r.clone(),
            _ => return Err(api_err("Name the roles to check, as a list.", vec!["roles".into()], r#"Write {"roles": ["APAC planners"]}."#)),
        };
        if roles.len() > 20 {
            return Err(api_err(format!("Check at most 20 roles at a time, not {}.", roles.len()), vec![], "Split the roles over several calls."));
        }
        let elements = args.get("elements").filter(|v| !v.is_null());
        if let Some(e) = elements {
            if !e.as_array().is_some_and(|a| a.len() <= 1000) {
                return Err(api_err("elements is a list of at most 1000 element names.", vec!["elements".into()], r#"Write {"elements": ["APAC", "AU01"]}."#));
            }
        }
        let dim = &self.meta.dimensions[di];
        let mut ids = Vec::new();
        for name in elements.and_then(Value::as_array).into_iter().flatten() {
            ids.push(Self::resolve(dim, &crate::compile::py_str_pub(name))?);
        }
        let doc = match &sandbox {
            Some(sid) => self.sandbox_document(self.sandbox_index(sid)?)?,
            None => self.source.clone().unwrap_or(Value::Null),
        };
        let grants: Vec<Value> = doc["dimensions"].as_array().into_iter().flatten()
            .find(|d| d.get("name").and_then(Value::as_str).is_some_and(|n| normalise(n) == normalise(&dim.name)))
            .and_then(|d| d.get("grants")).and_then(Value::as_array).cloned().unwrap_or_default();
        let pool = self.subset_pool(overlay, di);
        let mut targets = |g: &Value| -> Res<Vec<u32>> {
            if let Some(e) = g.get("element") {
                return Ok(vec![Self::resolve(dim, &crate::compile::py_str_pub(e))?]);
            }
            let name = normalise(&crate::compile::py_str_pub(&g["subset"]));
            match pool.iter().find(|s| normalise(&s.name) == name) {
                Some(s) => self.subset_members(di, s, overlay),
                None => Ok(Vec::new()),
            }
        };
        let mut out = Vec::new();
        for role in &roles {
            let role = role.as_str().unwrap().split_whitespace().collect::<Vec<_>>().join(" ");
            let rights = element_rights(dim, &grants, &role, &mut targets)?;
            let mut entry = Map::new();
            entry.insert("role".into(), json!(role));
            entry.insert("limited".into(), json!(rights.is_some()));
            if let Some(rights) = rights {
                let mut counts = Map::new();
                for lv in [2u8, 1, 0] {
                    let n = rights.iter().enumerate().filter(|(e, r)| !dim.elements[*e].deleted && r.level == lv).count();
                    counts.insert(RIGHTS[lv as usize].into(), json!(n));
                }
                entry.insert("counts".into(), Value::Object(counts));
                if elements.is_some() {
                    let mut shown = Vec::new();
                    for &e in &ids {
                        let r = rights[e as usize];
                        let mut item = Map::new();
                        item.insert("element".into(), json!(dim.elements[e as usize].name));
                        item.insert("right".into(), json!(RIGHTS[r.level as usize]));
                        if let Some(i) = r.grant {
                            let mut g = Map::new();
                            for k in ["element", "subset"] {
                                if let Some(v) = grants[i].get(k) {
                                    g.insert(k.into(), v.clone());
                                }
                            }
                            if g.is_empty() {
                                g.insert("dimension".into(), json!(dim.name)); // step 5a: a right on the dimension itself
                            }
                            item.insert("grant".into(), Value::Object(g));
                            if let Some(f) = r.from {
                                item.insert("inherited_from".into(), json!(dim.elements[f as usize].name));
                            }
                        }
                        shown.push(Value::Object(item));
                    }
                    entry.insert("elements".into(), json!(shown));
                }
            }
            out.push(Value::Object(entry));
        }
        Ok(json!({"context": self.context(None, sandbox.as_deref())?, "dimension": dim.name, "roles": out,
                  "note": "A role with no grant in this dimension is not limited by it."}))
    }
}
