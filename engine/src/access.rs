// SPDX-License-Identifier: AGPL-3.0-only
//! Rights at model and cube level, and tokens (milestone 10 steps 2 and 3,
//! docs/identity-and-access.md).
//!
//! One access store for the server, in the models folder (`access/access.json`), outside any
//! model: principals with their roles, grants (role, model, cube, right) and tokens (a hash of
//! each, never the token). Every change is appended to `access/log.jsonl` (who, when, what, before
//! and after). A server without a store checks nothing, as before; with one, every session is
//! checked, local ones too. The Explorer (127.0.0.1 and its link token) is server admin.
//!
//! The store is read again when its file changes, so `niisa grant`, `niisa token revoke` and the
//! admin tools take effect on the next call. A store that cannot be read refuses every call (it
//! fails closed) until it is fixed.
//!
//! A token belongs to one principal and can only narrow what it may do: to some models, and to a
//! ceiling (read or write). It is 256 random bits after `niisa_pat_` (so secret scanners find a
//! leaked one), shown once; the store keeps its SHA-256 hash, a short id, its expiry (90 days by
//! default, or never) and who made it. A session gives it at initialize (`niisa connect --token`,
//! later the HTTP transport's bearer header); a revoked or expired token refuses the session's
//! next call.

use crate::meta::normalise;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::SystemTime;

pub const SERVER_ADMIN: &str = "server-admin";
pub const NOBODY: &str = "nobody";
pub const TOKEN_PREFIX: &str = "niisa_pat_";
pub const TOKEN_DAYS: u64 = 90;
/// The key in initialize's `_meta` carrying a token (`niisa connect --token`).
pub const TOKEN_META: &str = "niisa/token";
/// The admin tools: offered only to a server admin of a server with an access store.
pub const ADMIN_TOOLS: [&str; 6] = ["list_access", "create_principal", "create_token", "revoke_token", "grant", "revoke"];
/// Offered when access control is off, to see that and to turn it on (the user, Dec 29).
pub const OFF_TOOLS: [&str; 2] = ["list_access", "create_principal"];
pub const OFF_NOTE: &str = "Access control is off on this server: it has no access store, so every session has every right, on every model.";
pub const OFF_INSTRUCTIONS: &str = "Access control is off on this server (no access store): every session has every right. Turn it on only when the person running the server asks (guide topic rights says how). ";

pub fn off_suggestion(by: &str) -> String {
    format!("To turn it on, call create_principal with turn_on: true: you ({by}) become server admin first, then a principal the store does not hold may do nothing, on every model of this server. Ask the person running the server first; they can also run niisa access on, or press Turn on in the Explorer's Access tab.")
}

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Debug)]
pub enum Right {
    None,
    Read,
    Write,
    Admin,
}

impl Right {
    pub fn parse(s: &str) -> Option<Right> {
        match s.to_ascii_lowercase().as_str() {
            "none" => Some(Right::None),
            "read" => Some(Right::Read),
            "write" => Some(Right::Write),
            "admin" => Some(Right::Admin),
            _ => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Right::None => "none",
            Right::Read => "read",
            Right::Write => "write",
            Right::Admin => "admin",
        }
    }
}

/// A tool's access class (tools.json "access"): what the call needs.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Class {
    Read,
    Write,
    Admin,
    Server,
}

impl Class {
    pub fn parse(s: &str) -> Option<Class> {
        match s {
            "read" => Some(Class::Read),
            "write" => Some(Class::Write),
            "admin" => Some(Class::Admin),
            "server" => Some(Class::Server),
            _ => None,
        }
    }
}

#[derive(Clone, Debug)]
pub struct Grant {
    pub role: String,
    pub model: String,
    pub cube: Option<String>,
    pub right: Right,
}

#[derive(Clone, Debug)]
pub struct Token {
    pub id: String,
    /// SHA-256 of the token, hex.
    pub hash: String,
    pub principal: String,
    /// None: every model the principal can reach.
    pub models: Option<Vec<String>>,
    /// None: the principal's rights; read or write: no more than that.
    pub ceiling: Option<Right>,
    /// Unix seconds; None: never.
    pub expires: Option<u64>,
    pub created: u64,
    pub created_by: String,
}

#[derive(Clone, Debug, Default)]
pub struct Store {
    /// By name as given; looked up without regard to case.
    pub principals: BTreeMap<String, (String, Vec<String>)>,
    pub roles: Vec<String>,
    pub grants: Vec<Grant>,
    pub tokens: Vec<Token>,
}

fn grant_json(g: &Grant) -> Value {
    let mut o = json!({"role": g.role, "model": g.model, "right": g.right.name()});
    if let Some(c) = &g.cube {
        o["cube"] = json!(c);
    }
    o
}

fn same(a: &str, b: &str) -> bool {
    a.eq_ignore_ascii_case(b)
}

pub fn now_secs() -> u64 {
    SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs())
}

pub fn iso_secs(secs: u64) -> String {
    crate::log::iso(secs as i64, 0)
}

pub fn hash(token: &str) -> String {
    use sha2::{Digest, Sha256};
    Sha256::digest(token.as_bytes()).iter().map(|b| format!("{b:02x}")).collect()
}

pub(crate) fn random_hex(bytes: usize) -> Result<String, String> {
    use std::io::Read;
    let mut buf = vec![0u8; bytes];
    std::fs::File::open("/dev/urandom").and_then(|mut f| f.read_exact(&mut buf)).map_err(|e| format!("no random bytes for a token: {e}"))?;
    Ok(buf.iter().map(|b| format!("{b:02x}")).collect())
}

impl Store {
    pub fn parse(text: &str) -> Result<Store, String> {
        let v: Value = serde_json::from_str(text).map_err(|e| format!("it is not JSON ({e})"))?;
        if v["format"] != 1 {
            return Err("its format is not 1".into());
        }
        let mut s = Store::default();
        for (name, p) in v["principals"].as_object().into_iter().flatten() {
            if let Some(problem) = crate::sessions::principal_problem(name) {
                return Err(problem);
            }
            let kind = p["kind"].as_str().unwrap_or("agent").to_string();
            let roles = p["roles"].as_array().into_iter().flatten().filter_map(|r| r.as_str().map(String::from)).collect();
            s.principals.insert(name.clone(), (kind, roles));
        }
        s.roles = v["roles"].as_object().into_iter().flatten().map(|(k, _)| k.clone()).collect();
        for g in v["grants"].as_array().into_iter().flatten() {
            let (Some(role), Some(model), Some(right)) = (g["role"].as_str(), g["model"].as_str(), g["right"].as_str().and_then(Right::parse)) else {
                return Err(format!("a grant is not (role, model, right): {g}"));
            };
            let cube = g["cube"].as_str().map(String::from);
            if cube.is_some() && right == Right::Admin {
                return Err(format!("a cube grant cannot be admin (admin is model level only): {g}"));
            }
            s.grants.push(Grant { role: role.into(), model: model.into(), cube, right });
        }
        for t in v["tokens"].as_array().into_iter().flatten() {
            let (Some(id), Some(hash), Some(principal)) = (t["id"].as_str(), t["hash"].as_str(), t["principal"].as_str()) else {
                return Err(format!("a token is not (id, hash, principal): {}", t["id"]));
            };
            let ceiling = match t["ceiling"].as_str() {
                None => None,
                Some(c) => Some(Right::parse(c).filter(|r| matches!(r, Right::Read | Right::Write)).ok_or_else(|| format!("token {id}'s ceiling is not read or write"))?),
            };
            let models = t["models"].as_array().map(|a| a.iter().filter_map(|m| m.as_str().map(String::from)).collect());
            s.tokens.push(Token { id: id.into(), hash: hash.into(), principal: principal.into(), models, ceiling, expires: t["expires"].as_u64(),
                                  created: t["created"].as_u64().unwrap_or(0), created_by: t["created_by"].as_str().unwrap_or("").into() });
        }
        Ok(s)
    }

    pub fn to_json(&self) -> Value {
        let principals: Map<String, Value> = self.principals.iter().map(|(n, (k, r))| (n.clone(), json!({"kind": k, "roles": r}))).collect();
        let roles: Map<String, Value> = self.roles.iter().map(|r| (r.clone(), json!({}))).collect();
        let grants: Vec<Value> = self.grants.iter().map(grant_json).collect();
        let tokens: Vec<Value> = self.tokens.iter().map(|t| json!({"id": t.id, "hash": t.hash, "principal": t.principal, "models": t.models,
            "ceiling": t.ceiling.map(Right::name), "expires": t.expires, "created": t.created, "created_by": t.created_by})).collect();
        json!({"format": 1, "principals": principals, "roles": roles, "grants": grants, "tokens": tokens})
    }

    /// What list_access shows: no hashes; times as ISO text.
    pub fn shown(&self, used: &HashMap<String, u64>) -> Value {
        let now = now_secs();
        let mut v = self.to_json();
        v.as_object_mut().unwrap().shift_remove("format");
        v["tokens"] = json!(self.tokens.iter().map(|t| json!({"id": t.id, "principal": t.principal, "models": t.models,
            "ceiling": t.ceiling.map(Right::name), "expires": t.expires.map(iso_secs), "expired": t.expires.is_some_and(|e| e <= now),
            "created": iso_secs(t.created), "created_by": t.created_by, "last_used": used.get(&t.id).copied().map(iso_secs)})).collect::<Vec<_>>());
        v
    }

    fn principal(&self, name: &str) -> Option<&(String, Vec<String>)> {
        self.principals.iter().find(|(n, _)| same(n, name)).map(|(_, p)| p)
    }

    pub fn token(&self, id: &str) -> Option<&Token> {
        self.tokens.iter().find(|t| t.id == id)
    }

    pub fn token_by_secret(&self, secret: &str) -> Option<&Token> {
        let h = hash(secret);
        self.tokens.iter().find(|t| t.hash == h)
    }

    /// What `principal` may do: its roles' grants (a principal the store does not hold has none).
    pub fn rights(self: &Arc<Self>, principal: &str) -> Rights {
        let roles: Vec<String> = self.principal(principal).map(|p| p.1.clone()).unwrap_or_default();
        let admin = roles.iter().any(|r| same(r, SERVER_ADMIN));
        Rights { all: admin, server_admin: admin, principal: principal.to_string(), token: None, roles, store: Some(self.clone()),
                 models: None, ceiling: Right::Admin }
    }

    /// What one role may do (the Explorer's view as a role): its grants alone.
    pub fn role_rights(self: &Arc<Self>, role: &str) -> Rights {
        let admin = same(role, SERVER_ADMIN);
        Rights { all: admin, server_admin: admin, principal: String::new(), token: None, roles: vec![role.to_string()], store: Some(self.clone()),
                 models: None, ceiling: Right::Admin }
    }

    /// What a session holding `token` may do: its principal's rights, cut to the token's models and ceiling.
    pub fn token_rights(self: &Arc<Self>, token: &Token) -> Rights {
        let mut r = self.rights(&token.principal);
        r.token = Some(token.id.clone());
        r.models = token.models.clone();
        r.ceiling = token.ceiling.unwrap_or(Right::Admin);
        r.all = r.server_admin && r.models.is_none() && r.ceiling == Right::Admin;
        r
    }

    fn add_role(&mut self, r: &str) {
        if !self.roles.iter().any(|x| same(x, r)) {
            self.roles.push(r.to_string());
        }
    }

    // ---- Changes, shared by the command line and the admin tools: what changed, or the problem ----

    /// `name` holds server-admin (added, as a person, when the store does not hold it).
    pub fn keep_admin(&mut self, name: &str) -> Result<(), String> {
        let key = self.principals.keys().find(|k| same(k, name)).cloned();
        match key {
            Some(k) => {
                let roles = &mut self.principals.get_mut(&k).unwrap().1;
                if !roles.iter().any(|r| r == SERVER_ADMIN) {
                    roles.push(SERVER_ADMIN.into());
                }
                Ok(())
            }
            None => self.set_principal(name, Some(vec![SERVER_ADMIN.into()]), Some("person")).map(|_| ()),
        }
    }

    pub fn set_principal(&mut self, name: &str, roles: Option<Vec<String>>, kind: Option<&str>) -> Result<Value, String> {
        if let Some(p) = crate::sessions::principal_problem(name) {
            return Err(p);
        }
        if kind.is_some_and(|k| k != "agent" && k != "person") {
            return Err(format!("kind is agent or person, not '{}'.", kind.unwrap_or("")));
        }
        if let Some(r) = roles.as_ref().and_then(|rs| rs.iter().find(|r| crate::sessions::principal_problem(r).is_some())) {
            return Err(format!("Role '{r}' is not a name niisa takes: use 1 to 64 letters, digits, '.', '_', '-' or '@'."));
        }
        let key = self.principals.keys().find(|k| same(k, name)).cloned().unwrap_or_else(|| name.to_string());
        let entry = self.principals.entry(key.clone()).or_insert_with(|| ("agent".into(), Vec::new()));
        if let Some(k) = kind {
            entry.0 = k.to_string();
        }
        if let Some(rs) = &roles {
            entry.1 = rs.clone();
        }
        for r in roles.iter().flatten() {
            self.add_role(r);
        }
        let (kind, roles) = self.principals[&key].clone();
        Ok(json!({"op": "principal", "principal": key, "kind": kind, "roles": roles}))
    }

    /// Takes the principal out, with its tokens.
    pub fn remove_principal(&mut self, name: &str) -> Result<Value, String> {
        let key = self.principals.keys().find(|k| same(k, name)).cloned().ok_or_else(|| format!("There is no principal '{name}'."))?;
        self.principals.remove(&key);
        let gone: Vec<String> = self.tokens.iter().filter(|t| same(&t.principal, &key)).map(|t| t.id.clone()).collect();
        self.tokens.retain(|t| !same(&t.principal, &key));
        Ok(json!({"op": "remove_principal", "principal": key, "tokens_revoked": gone}))
    }

    pub fn set_grant(&mut self, role: &str, model: &str, cube: Option<&str>, right: &str) -> Result<Value, String> {
        let right = Right::parse(right).ok_or_else(|| format!("right is none, read, write or admin, not '{right}'."))?;
        if cube.is_some() && right == Right::Admin {
            return Err("admin is a model right: a cube takes none, read or write.".into());
        }
        if let Some(p) = crate::sessions::principal_problem(role) {
            return Err(p.replace("Principal", "Role"));
        }
        self.drop_grant(role, model, cube);
        self.add_role(role);
        self.grants.push(Grant { role: role.into(), model: model.into(), cube: cube.map(String::from), right });
        Ok(json!({"op": "grant", "role": role, "model": model, "cube": cube, "right": right.name()}))
    }

    fn drop_grant(&mut self, role: &str, model: &str, cube: Option<&str>) -> bool {
        let before = self.grants.len();
        self.grants.retain(|g| !(same(&g.role, role) && normalise(&g.model) == normalise(model)
            && match (&g.cube, cube) { (None, None) => true, (Some(a), Some(b)) => normalise(a) == normalise(b), _ => false }));
        self.grants.len() != before
    }

    pub fn remove_grant(&mut self, role: &str, model: &str, cube: Option<&str>) -> Result<Value, String> {
        if !self.drop_grant(role, model, cube) {
            let on = cube.map_or_else(|| model.to_string(), |c| format!("{model}/{c}"));
            return Err(format!("Role '{role}' has no grant on {on}."));
        }
        Ok(json!({"op": "revoke", "role": role, "model": model, "cube": cube}))
    }

    /// A new token for `principal`: (the token, shown once; what changed).
    pub fn create_token(&mut self, principal: &str, models: Option<Vec<String>>, ceiling: Option<&str>, days: Option<u64>, by: &str)
                        -> Result<(String, Value), String> {
        let key = self.principals.keys().find(|k| same(k, principal)).cloned()
            .ok_or_else(|| format!("There is no principal '{principal}': create it first (niisa principal, or create_principal)."))?;
        let ceiling = match ceiling {
            None => None,
            Some(c) => Some(Right::parse(c).filter(|r| matches!(r, Right::Read | Right::Write)).ok_or_else(|| format!("ceiling is read or write, not '{c}'."))?),
        };
        if models.as_ref().is_some_and(|m| m.is_empty()) {
            return Err("models lists the models the token reaches; leave it out for every model the principal can reach.".into());
        }
        let secret = format!("{TOKEN_PREFIX}{}", random_hex(32)?);
        let mut id = random_hex(4)?;
        while self.token(&id).is_some() {
            id = random_hex(4)?;
        }
        let now = now_secs();
        let t = Token { id: id.clone(), hash: hash(&secret), principal: key.clone(), models, ceiling, expires: days.map(|d| now + d * 86_400),
                        created: now, created_by: by.to_string() };
        let what = json!({"op": "create_token", "id": id, "principal": key, "models": t.models, "ceiling": t.ceiling.map(Right::name),
                          "expires": t.expires.map(iso_secs)});
        self.tokens.push(t);
        Ok((secret, what))
    }

    pub fn revoke_token(&mut self, id: &str) -> Result<Value, String> {
        let t = self.token(id).cloned().ok_or_else(|| format!("There is no token '{id}'."))?;
        self.tokens.retain(|x| x.id != id);
        Ok(json!({"op": "revoke_token", "id": id, "principal": t.principal}))
    }
}

/// `30d`, `90` (days) or `never`: the days a token lasts (None: never).
pub fn parse_expiry(s: Option<&str>) -> Result<Option<u64>, String> {
    match s.map(str::trim) {
        None | Some("") => Ok(Some(TOKEN_DAYS)),
        Some("never") => Ok(None),
        Some(x) => x.trim_end_matches('d').parse::<u64>().ok().filter(|d| (1..=3650).contains(d)).map(Some)
            .ok_or_else(|| format!("expires is a number of days (1 to 3650, e.g. \"30d\") or \"never\", not '{x}'.")),
    }
}

/// What one caller may do.
#[derive(Clone)]
pub struct Rights {
    /// Server admin without a narrowing token, the Explorer, or a server without an access
    /// store: everything.
    pub all: bool,
    pub server_admin: bool,
    pub principal: String,
    /// The token the session gave (its id).
    pub token: Option<String>,
    roles: Vec<String>,
    store: Option<Arc<Store>>,
    /// The token's narrowing: its models, and its ceiling.
    models: Option<Vec<String>>,
    ceiling: Right,
}

impl Rights {
    pub fn everything(principal: &str) -> Rights {
        Rights { all: true, server_admin: true, principal: principal.to_string(), token: None, roles: Vec::new(), store: None, models: None,
                 ceiling: Right::Admin }
    }

    fn grants(&self) -> impl Iterator<Item = &Grant> {
        self.store.iter().flat_map(|s| s.grants.iter()).filter(|g| self.roles.iter().any(|r| same(r, &g.role)))
    }

    fn cut(&self, model: &str, r: Right) -> Right {
        if self.models.as_ref().is_some_and(|ms| !ms.iter().any(|m| normalise(m) == normalise(model))) {
            return Right::None;
        }
        r.min(self.ceiling)
    }

    /// The roles whose element grants limit what this caller sees (security step 1c), or None: a
    /// server admin, the Explorer, or a server without an access store sees everything.
    pub fn element_roles(&self) -> Option<Vec<String>> {
        (!self.all && !self.server_admin).then(|| self.roles.clone())
    }

    /// The right on the model as a whole (the highest of the caller's roles).
    pub fn model(&self, model: &str) -> Right {
        if self.all {
            return Right::Admin;
        }
        let r = if self.server_admin {
            Right::Admin
        } else {
            self.grants().filter(|g| g.cube.is_none() && normalise(&g.model) == normalise(model)).map(|g| g.right).max().unwrap_or(Right::None)
        };
        self.cut(model, r)
    }

    /// The right on a cube: for each role, its cube grant if it has one (never above write),
    /// else its model grant; the highest across roles.
    pub fn cube(&self, model: &str, cube: &str) -> Right {
        if self.all {
            return Right::Admin;
        }
        if self.server_admin {
            return self.cut(model, Right::Admin);
        }
        let mut best = Right::None;
        for role in &self.roles {
            let mine = || self.store.iter().flat_map(|s| s.grants.iter()).filter(|g| same(&g.role, role) && normalise(&g.model) == normalise(model));
            let r = mine().find(|g| g.cube.as_deref().is_some_and(|c| normalise(c) == normalise(cube))).map(|g| g.right.min(Right::Write))
                .or_else(|| mine().filter(|g| g.cube.is_none()).map(|g| g.right).max())
                .unwrap_or(Right::None);
            best = best.max(r);
        }
        self.cut(model, best)
    }

    /// The highest right anywhere in the model (on it, or on one of its cubes).
    pub fn anywhere(&self, model: &str) -> Right {
        if self.all {
            return Right::Admin;
        }
        let r = if self.server_admin {
            Right::Admin
        } else {
            self.grants().filter(|g| normalise(&g.model) == normalise(model)).map(|g| g.right).max().unwrap_or(Right::None)
        };
        self.cut(model, r)
    }

    /// The roles that count in a model's element and cell rights, each with the cubes (of
    /// `cubes`) it cannot read (access.py roles_in). A role with no right anywhere in the model is
    /// left out: it has no grants there, so counted it would be limited nowhere and open every
    /// element.
    pub fn roles_in(&self, model: &str, cubes: &[String]) -> Vec<(String, Vec<String>)> {
        self.roles.iter().filter_map(|role| {
            let one = Rights { roles: vec![role.clone()], ..self.clone() };
            (one.anywhere(model) >= Right::Read).then(|| (role.clone(), cubes.iter().filter(|c| !one.sees_cube(model, c)).cloned().collect()))
        }).collect()
    }

    /// Whether the model is listed at all.
    pub fn sees_model(&self, model: &str) -> bool {
        self.anywhere(model) >= Right::Read
    }

    pub fn sees_cube(&self, model: &str, cube: &str) -> bool {
        self.cube(model, cube) >= Right::Read
    }
}

pub fn store_path(folder: &Path) -> PathBuf {
    folder.join("access").join("access.json")
}

pub fn log_path(folder: &Path) -> PathBuf {
    folder.join("access").join("log.jsonl")
}

/// Why a folder without access.json is not one that never had a store (which checks nothing): its
/// log says there was one. Dec 20: with the file gone, a principal who could only read could do
/// everything.
fn lost(folder: &Path) -> Option<String> {
    let (path, log) = (store_path(folder), log_path(folder));
    if path.exists() || !std::fs::metadata(&log).is_ok_and(|m| m.len() > 0) {
        return None;
    }
    Some(format!("The access store {} is missing, and {} says there was one. Restore it from a backup, or save the \"after\" of the log's last line as access.json. To go on without one, so that nothing is checked, move the log away.", path.display(), log.display()))
}

fn store_broken(problem: String) -> Value {
    json!({"error": "AccessStoreBroken", "problem": problem, "valid_options": [],
           "suggestion": "Tell the person running the server: fix the access store (niisa access shows it, niisa grant and niisa principal change it). Every call is refused until it can be read."})
}

pub fn token_refused(problem: &str) -> Value {
    json!({"error": "TokenInvalid", "problem": format!("This session's token cannot be used: {problem}."), "valid_options": [],
           "suggestion": "Ask a server admin for a new token (niisa token create, or create_token), and connect again with it."})
}

/// When each token was last used (Unix seconds), kept in memory and written to
/// access/last_used.json at most once a minute.
static USED: Mutex<Option<(HashMap<String, u64>, u64)>> = Mutex::new(None);

fn used_path(folder: &Path) -> PathBuf {
    folder.join("access").join("last_used.json")
}

pub fn last_used(folder: &Path) -> HashMap<String, u64> {
    let mut map: HashMap<String, u64> = std::fs::read_to_string(used_path(folder)).ok().and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_default();
    if let Some((mem, _)) = USED.lock().unwrap_or_else(|p| p.into_inner()).as_ref() {
        for (k, v) in mem {
            let e = map.entry(k.clone()).or_insert(0);
            *e = (*e).max(*v);
        }
    }
    map
}

fn touch(folder: &Path, id: &str) {
    let now = now_secs();
    let mut used = USED.lock().unwrap_or_else(|p| p.into_inner());
    let (map, flushed) = used.get_or_insert_with(|| (HashMap::new(), 0));
    // A token's first use is written at once (niisa token list shows it); then once a minute.
    let first = map.insert(id.to_string(), now).is_none();
    if first || now >= *flushed + 60 {
        *flushed = now;
        let mut all: HashMap<String, u64> = std::fs::read_to_string(used_path(folder)).ok().and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_default();
        all.extend(map.iter().map(|(k, v)| (k.clone(), *v)));
        let _ = crate::persist::write_atomic(&used_path(folder), json!(all).to_string().as_bytes());
    }
}

/// The models folder of the running server, for tokens given at initialize.
static FOLDER: OnceLock<PathBuf> = OnceLock::new();

pub fn set_folder(folder: &Path) {
    let _ = FOLDER.set(folder.to_path_buf());
}

/// A token given at initialize: (its id, its principal), or why it is refused.
pub fn token_at_initialize(secret: &str) -> Result<(String, String), String> {
    let folder = FOLDER.get().ok_or("this server serves no models folder, so it holds no tokens")?;
    let path = store_path(folder);
    let store = Store::parse(&std::fs::read_to_string(&path).map_err(|_| "this server has no access store, so it holds no tokens".to_string())?)?;
    let t = store.token_by_secret(secret.trim()).ok_or("it is not a token of this server (or it was revoked)")?;
    Ok((t.id.clone(), t.principal.clone()))
}

/// The models folder whose access store this server uses.
pub fn folder() -> Option<PathBuf> {
    FOLDER.get().cloned()
}

/// A bearer token sent over HTTP (step 4): its id and principal when it is this server's and has
/// not expired. The problem is for the log only; the client gets a bare 401.
pub fn check_bearer(secret: &str) -> Result<(String, String), String> {
    let folder = FOLDER.get().ok_or("no models folder")?;
    let store = Store::parse(&std::fs::read_to_string(store_path(folder)).map_err(|_| "no access store".to_string())?)?;
    let t = store.token_by_secret(secret.trim()).ok_or("unknown or revoked token")?;
    if t.expires.is_some_and(|e| e <= now_secs()) {
        return Err(format!("token {} expired", t.id));
    }
    Ok((t.id.clone(), t.principal.clone()))
}

/// Why the HTTP server may not start on this folder (step 4): it needs an access store with a
/// server admin, so that someone can make tokens and nothing answers without one.
pub fn http_problem(folder: &Path) -> Option<String> {
    let fix = "run niisa init, or niisa principal NAME --role server-admin then niisa token create --principal NAME";
    let text = match std::fs::read_to_string(store_path(folder)) {
        Ok(t) => t,
        Err(_) => return Some(format!("--http needs an access store in {} ({fix}).", folder.display())),
    };
    match Store::parse(&text) {
        Err(e) => Some(format!("--http: the access store cannot be read: {e}.")),
        Ok(store) if !store.principals.values().any(|(_, roles)| roles.iter().any(|r| r.eq_ignore_ascii_case(SERVER_ADMIN))) => {
            Some(format!("--http needs a server admin in the access store ({fix})."))
        }
        Ok(_) => None,
    }
}

/// The access store of a models folder, read again when its file changes.
pub struct Watch {
    folder: Option<PathBuf>,
    seen: Mutex<(Option<SystemTime>, Result<Option<Arc<Store>>, String>)>,
}

impl Watch {
    pub fn new(folder: Option<&Path>) -> Watch {
        if let Some(f) = folder {
            set_folder(f);
        }
        Watch { folder: folder.map(Path::to_path_buf), seen: Mutex::new((None, Ok(None))) }
    }

    pub fn folder(&self) -> Option<&Path> {
        self.folder.as_deref()
    }

    /// The store as its file is now: None when there is none (nothing is checked); Err when it
    /// cannot be read (every call is refused).
    pub fn current(&self) -> Result<Option<Arc<Store>>, String> {
        let Some(folder) = &self.folder else { return Ok(None) };
        let path = store_path(folder);
        let modified = std::fs::metadata(&path).and_then(|m| m.modified()).ok();
        let mut seen = self.seen.lock().unwrap_or_else(|p| p.into_inner());
        if seen.0 != modified || modified.is_none() {
            seen.1 = match modified {
                None => lost(folder).map_or(Ok(None), Err),
                Some(_) => match std::fs::read_to_string(&path) {
                    Ok(text) => Store::parse(&text).map(|s| Some(Arc::new(s))).map_err(|e| format!("The access store {} cannot be used: {e}.", path.display())),
                    Err(e) => Err(format!("The access store {} cannot be read: {e}.", path.display())),
                },
            };
            if let Err(e) = &seen.1 {
                crate::log::event(crate::log::Level::Error, "access_store", json!({"problem": e}));
            }
            seen.0 = modified;
        }
        seen.1.clone()
    }

    /// What the call running on this thread may do, or its refusal.
    pub fn for_caller(&self) -> Result<Rights, Value> {
        let by = crate::sessions::caller().0;
        let principal = by["principal"].as_str().map(String::from).unwrap_or_else(crate::sessions::server_principal);
        // The Explorer is server admin (its link token, 127.0.0.1); a call outside any session
        // (no transport: the engine's own) is not an agent's.
        if matches!(by["kind"].as_str(), Some("explorer") | Some("not recorded")) {
            return Ok(Rights::everything(&principal));
        }
        if let Some(problem) = by["token_problem"].as_str() {
            return Err(token_refused(problem));
        }
        let store = self.current().map_err(store_broken)?;
        match (store, by["token"].as_str()) {
            (None, None) => Ok(Rights::everything(&principal)),
            (None, Some(_)) => Err(token_refused("this server has no access store now")),
            (Some(store), None) => Ok(store.rights(&principal)),
            (Some(store), Some(id)) => {
                let t = store.token(id).ok_or_else(|| token_refused("it was revoked"))?;
                if t.expires.is_some_and(|e| e <= now_secs()) {
                    return Err(token_refused(&format!("it expired at {}", iso_secs(t.expires.unwrap_or(0)))));
                }
                if let Some(f) = &self.folder {
                    touch(f, id);
                }
                Ok(store.token_rights(t))
            }
        }
    }
}

/// Read the store to change it: an empty one with the built-in roles when there is none yet.
pub fn load_for_change(folder: &Path) -> Result<Store, String> {
    let path = store_path(folder);
    if let Some(problem) = lost(folder) {
        return Err(problem);
    }
    if !path.exists() {
        return Ok(Store { roles: vec![SERVER_ADMIN.into(), NOBODY.into()], ..Default::default() });
    }
    Store::parse(&std::fs::read_to_string(&path).map_err(|e| e.to_string())?)
}

/// Save the store and append the change to the access log.
pub fn save(folder: &Path, before: &Store, after: &Store, by: &str, what: Value) -> Result<(), String> {
    let dir = folder.join("access");
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let line = json!({"ts": crate::log::now_iso(), "by": by, "what": what, "before": before.to_json(), "after": after.to_json()});
    use std::io::Write;
    let mut f = std::fs::OpenOptions::new().create(true).append(true).open(log_path(folder)).map_err(|e| e.to_string())?;
    writeln!(f, "{line}").and_then(|_| f.sync_all()).map_err(|e| e.to_string())?;
    crate::persist::write_atomic(&store_path(folder), serde_json::to_string_pretty(&after.to_json()).unwrap().as_bytes())?;
    // Only its owner reads it (it holds token hashes and who may do what).
    use std::os::unix::fs::PermissionsExt;
    let _ = std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700));
    for f in [store_path(folder), log_path(folder)] {
        let _ = std::fs::set_permissions(&f, std::fs::Permissions::from_mode(0o600));
    }
    Ok(())
}

/// One change to the store, made and saved, logged as by `by`: what changed.
///
/// The first change, the one that makes the store and so turns access control on, keeps `by` (the
/// person running the server, or the session's principal) as server admin, so that turning it on
/// never locks out whoever did it (the user, Dec 29). The answer says so in turned_on.
pub fn change(folder: &Path, by: &str, op: impl FnOnce(&mut Store) -> Result<Value, String>) -> Result<Value, String> {
    let before = load_for_change(folder)?;
    let first = !store_path(folder).exists();
    let mut after = before.clone();
    let mut what = op(&mut after)?;
    if first {
        after.keep_admin(by)?;
        if let Some(o) = what.as_object_mut() {
            o.insert("turned_on".into(), json!({"server_admin": by,
                "note": format!("Access control is now on for every model of this server: {by} is server admin, and a principal the store does not hold may do nothing.")}));
        }
    }
    save(folder, &before, &after, by, what.clone())?;
    Ok(what)
}

/// Whether access control is off: a models folder with no store (and none lost), so nothing is checked.
pub fn is_off(folder: &Path) -> bool {
    !store_path(folder).exists() && lost(folder).is_none()
}

/// Turn access control on (the user, Dec 29: `niisa access on`, the Explorer's and Niisa Control's
/// button, create_principal with turn_on): a store holding `admin` as server admin.
pub fn turn_on(folder: &Path, admin: &str) -> Result<Value, String> {
    if store_path(folder).exists() {
        return Err(format!("Access control is already on: {} exists.", store_path(folder).display()));
    }
    change(folder, admin, |st| st.set_principal(admin, None, Some("person")))
}

/// A file only its owner can read (a token).
pub fn write_private(path: &Path, text: &str) -> Result<(), String> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    if let Some(d) = path.parent() {
        std::fs::create_dir_all(d).map_err(|e| e.to_string())?;
    }
    let _ = std::fs::remove_file(path);
    let mut f = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(path).map_err(|e| format!("{}: {e}", path.display()))?;
    f.write_all(text.as_bytes()).and_then(|_| f.sync_all()).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store(grants: &[(&str, &str, Option<&str>, &str)]) -> Arc<Store> {
        let mut s = Store::default();
        s.principals.insert("drone".into(), ("agent".into(), vec!["fc".into(), "rd".into()]));
        s.principals.insert("boss".into(), ("person".into(), vec![SERVER_ADMIN.into()]));
        for (role, model, cube, right) in grants {
            s.grants.push(Grant { role: role.to_string(), model: model.to_string(), cube: cube.map(String::from), right: Right::parse(right).unwrap() });
        }
        Arc::new(s)
    }

    #[test]
    fn a_cube_grant_overrides_the_model_grant_either_way_but_never_above_write() {
        let s = store(&[("fc", "Plan", None, "read"), ("fc", "Plan", Some("Forecast"), "write"), ("fc", "Plan", Some("Payroll"), "none")]);
        let r = s.rights("DRONE");
        assert_eq!((r.model("plan"), r.cube("Plan", "forecast"), r.cube("Plan", "Payroll"), r.cube("Plan", "Sales")),
                   (Right::Read, Right::Write, Right::None, Right::Read));
        assert!(!r.sees_model("Other") && r.sees_model("Plan") && !r.sees_cube("Plan", "Payroll"));
    }

    #[test]
    fn the_highest_right_across_roles_wins() {
        let s = store(&[("fc", "Plan", Some("Payroll"), "none"), ("rd", "Plan", None, "read")]);
        let r = s.rights("drone");
        assert_eq!((r.cube("Plan", "Payroll"), r.cube("Plan", "Sales"), r.model("Plan")), (Right::Read, Right::Read, Right::Read));
    }

    #[test]
    fn server_admins_have_everything_and_strangers_nothing() {
        let s = store(&[]);
        assert_eq!(s.rights("boss").cube("Any", "Thing"), Right::Admin);
        let stranger = s.rights("someone");
        assert!(!stranger.all && stranger.anywhere("Plan") == Right::None);
    }

    #[test]
    fn a_store_round_trips_and_refuses_an_admin_cube_grant() {
        let s = store(&[("fc", "Plan", Some("Forecast"), "write")]);
        let again = Store::parse(&s.to_json().to_string()).unwrap();
        assert_eq!(again.to_json(), s.to_json());
        let bad = json!({"format": 1, "grants": [{"role": "fc", "model": "Plan", "cube": "F", "right": "admin"}]});
        assert!(Store::parse(&bad.to_string()).unwrap_err().contains("model level only"));
    }

    #[test]
    fn a_token_narrows_its_principal_to_its_models_and_ceiling() {
        let mut s = (*store(&[("fc", "Plan", None, "write"), ("fc", "Other", None, "write")])).clone();
        let (secret, _) = s.create_token("drone", Some(vec!["plan".into()]), Some("read"), Some(30), "boss").unwrap();
        let (admin_secret, _) = s.create_token("BOSS", None, None, None, "boss").unwrap();
        assert!(secret.starts_with(TOKEN_PREFIX) && secret.len() == TOKEN_PREFIX.len() + 64);
        let s = Arc::new(s);
        let t = s.token_by_secret(&secret).unwrap().clone();
        assert_eq!(t.hash, hash(&secret));
        assert!(!s.to_json().to_string().contains(&secret), "the store keeps the hash, never the token");
        let r = s.token_rights(&t);
        assert_eq!((r.model("Plan"), r.cube("Plan", "X"), r.model("Other")), (Right::Read, Right::Read, Right::None));
        let full = s.token_rights(s.token_by_secret(&admin_secret).unwrap());
        assert!(full.all && full.token.is_some());
        let again = Store::parse(&s.to_json().to_string()).unwrap();
        assert_eq!(again.to_json(), s.to_json());
    }

    #[test]
    fn expiry_takes_days_or_never() {
        assert_eq!(parse_expiry(None).unwrap(), Some(TOKEN_DAYS));
        assert_eq!((parse_expiry(Some("30d")).unwrap(), parse_expiry(Some("never")).unwrap()), (Some(30), None));
        assert!(parse_expiry(Some("0d")).is_err() && parse_expiry(Some("soon")).is_err());
    }
}
