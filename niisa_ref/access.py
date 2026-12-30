# SPDX-License-Identifier: AGPL-3.0-only
"""Rights at model and cube level (milestone 10 step 2, docs/identity-and-access.md): the
reference for engine/src/access.rs. The access store (access/access.json in the models folder)
holds principals with their roles, and grants (role, model, cube, right). A principal the store
does not hold has no rights; server-admin has every right."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .model import normalise

SERVER_ADMIN = "server-admin"
NOBODY = "nobody"
TOKEN_PREFIX = "niisa_pat_"
TOKEN_DAYS = 90
TOKEN_META = "niisa/token"
NAME = re.compile(r"[A-Za-z0-9._@-]{1,64}")
RIGHTS = ["none", "read", "write", "admin"]  # in order
NONE, READ, WRITE, ADMIN = range(4)


def store_path(folder: str) -> str:
    return os.path.join(folder, "access", "access.json")


@dataclass
class Grant:
    role: str
    model: str
    cube: Optional[str]
    right: int


def iso_secs(secs: int) -> str:
    return datetime.fromtimestamp(secs, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def name_problem(name: str, what: str = "Principal") -> Optional[str]:
    if isinstance(name, str) and NAME.fullmatch(name):
        return None
    return f"{what} '{name}' is not a name niisa takes: use 1 to 64 letters, digits, '.', '_', '-' or '@'."


def parse_expiry(s: Optional[str]) -> Optional[int]:
    """`30d`, `90` (days) or `never`: the days a token lasts (None: never); ValueError otherwise."""
    x = (s or "").strip()
    if not x:
        return TOKEN_DAYS
    if x == "never":
        return None
    digits = x.rstrip("d")
    if digits.isdigit() and 1 <= int(digits) <= 3650:
        return int(digits)
    raise ValueError(f"expires is a number of days (1 to 3650, e.g. \"30d\") or \"never\", not '{x}'.")


@dataclass
class Token:
    id: str
    hash: str
    principal: str
    models: Optional[List[str]]
    ceiling: Optional[int]
    expires: Optional[int]
    created: int
    created_by: str


@dataclass
class Store:
    principals: Dict[str, Tuple[str, List[str]]] = field(default_factory=dict)
    grants: List[Grant] = field(default_factory=list)
    roles: List[str] = field(default_factory=list)
    tokens: List[Token] = field(default_factory=list)

    @staticmethod
    def parse(text: str) -> "Store":
        v = json.loads(text)
        if v.get("format") != 1:
            raise ValueError("its format is not 1")
        s = Store()
        for name, p in (v.get("principals") or {}).items():
            s.principals[name] = (p.get("kind", "agent"), [r for r in p.get("roles", []) if isinstance(r, str)])
        for g in v.get("grants") or []:
            right = RIGHTS.index(g["right"].lower())
            if g.get("cube") is not None and right == ADMIN:
                raise ValueError("a cube grant cannot be admin (admin is model level only)")
            s.grants.append(Grant(g["role"], g["model"], g.get("cube"), right))
        s.roles = list((v.get("roles") or {}).keys())
        for t in v.get("tokens") or []:
            ceiling = RIGHTS.index(t["ceiling"]) if t.get("ceiling") else None
            s.tokens.append(Token(t["id"], t["hash"], t["principal"], t.get("models"), ceiling, t.get("expires"),
                                  t.get("created", 0), t.get("created_by", "")))
        return s

    def to_json(self) -> dict:
        def grant(g: Grant) -> dict:
            return {"role": g.role, "model": g.model, "right": RIGHTS[g.right], **({"cube": g.cube} if g.cube is not None else {})}
        return {"format": 1, "principals": {n: {"kind": k, "roles": r} for n, (k, r) in sorted(self.principals.items())},
                "roles": {r: {} for r in self.roles}, "grants": [grant(g) for g in self.grants],
                "tokens": [{"id": t.id, "hash": t.hash, "principal": t.principal, "models": t.models,
                            "ceiling": RIGHTS[t.ceiling] if t.ceiling is not None else None, "expires": t.expires,
                            "created": t.created, "created_by": t.created_by} for t in self.tokens]}

    def shown(self, used: Dict[str, int]) -> dict:
        now = int(time.time())
        v = self.to_json()
        del v["format"]
        v["tokens"] = [{"id": t.id, "principal": t.principal, "models": t.models,
                        "ceiling": RIGHTS[t.ceiling] if t.ceiling is not None else None,
                        "expires": iso_secs(t.expires) if t.expires is not None else None,
                        "expired": t.expires is not None and t.expires <= now, "created": iso_secs(t.created),
                        "created_by": t.created_by, "last_used": iso_secs(used[t.id]) if t.id in used else None} for t in self.tokens]
        return v

    def token(self, tid: str) -> Optional[Token]:
        return next((t for t in self.tokens if t.id == tid), None)

    def _key(self, name: str) -> Optional[str]:
        return next((k for k in self.principals if k.lower() == name.lower()), None)

    def _add_role(self, r: str) -> None:
        if not any(x.lower() == r.lower() for x in self.roles):
            self.roles.append(r)

    # ---- changes (access.rs Store): what changed, or ValueError with the problem ----
    def keep_admin(self, name: str) -> None:
        """`name` holds server-admin (added, as a person, when the store does not hold it)."""
        key = self._key(name)
        if key is None:
            self.set_principal(name, [SERVER_ADMIN], "person")
        elif SERVER_ADMIN not in self.principals[key][1]:
            k, r = self.principals[key]
            self.principals[key] = (k, [*r, SERVER_ADMIN])

    def set_principal(self, name: str, roles: Optional[List[str]], kind: Optional[str]) -> dict:
        p = name_problem(name)
        if p:
            raise ValueError(p)
        if kind is not None and kind not in ("agent", "person"):
            raise ValueError(f"kind is agent or person, not '{kind}'.")
        bad = next((r for r in roles or [] if name_problem(r)), None)
        if bad is not None:
            raise ValueError(f"Role '{bad}' is not a name niisa takes: use 1 to 64 letters, digits, '.', '_', '-' or '@'.")
        key = self._key(name) or name
        k, r = self.principals.get(key, ("agent", []))
        self.principals[key] = (kind or k, list(roles) if roles is not None else r)
        for x in roles or []:
            self._add_role(x)
        k, r = self.principals[key]
        return {"op": "principal", "principal": key, "kind": k, "roles": r}

    def remove_principal(self, name: str) -> dict:
        key = self._key(name)
        if key is None:
            raise ValueError(f"There is no principal '{name}'.")
        del self.principals[key]
        gone = [t.id for t in self.tokens if t.principal.lower() == key.lower()]
        self.tokens = [t for t in self.tokens if t.principal.lower() != key.lower()]
        return {"op": "remove_principal", "principal": key, "tokens_revoked": gone}

    def _drop_grant(self, role: str, model: str, cube: Optional[str]) -> bool:
        before = len(self.grants)
        self.grants = [g for g in self.grants if not (g.role.lower() == role.lower() and normalise(g.model) == normalise(model) and (
            (g.cube is None and cube is None) or (g.cube is not None and cube is not None and normalise(g.cube) == normalise(cube))))]
        return len(self.grants) != before

    def set_grant(self, role: str, model: str, cube: Optional[str], right: str) -> dict:
        if right.lower() not in RIGHTS:
            raise ValueError(f"right is none, read, write or admin, not '{right}'.")
        r = RIGHTS.index(right.lower())
        if cube is not None and r == ADMIN:
            raise ValueError("admin is a model right: a cube takes none, read or write.")
        p = name_problem(role, "Role")
        if p:
            raise ValueError(p)
        self._drop_grant(role, model, cube)
        self._add_role(role)
        self.grants.append(Grant(role, model, cube, r))
        return {"op": "grant", "role": role, "model": model, "cube": cube, "right": RIGHTS[r]}

    def remove_grant(self, role: str, model: str, cube: Optional[str]) -> dict:
        if not self._drop_grant(role, model, cube):
            on = f"{model}/{cube}" if cube is not None else model
            raise ValueError(f"Role '{role}' has no grant on {on}.")
        return {"op": "revoke", "role": role, "model": model, "cube": cube}

    def create_token(self, principal: str, models: Optional[List[str]], ceiling: Optional[str], days: Optional[int], by: str) -> tuple:
        key = self._key(principal)
        if key is None:
            raise ValueError(f"There is no principal '{principal}': create it first (niisa principal, or create_principal).")
        if ceiling is not None and ceiling.lower() not in ("read", "write"):
            raise ValueError(f"ceiling is read or write, not '{ceiling}'.")
        if models is not None and not models:
            raise ValueError("models lists the models the token reaches; leave it out for every model the principal can reach.")
        secret = TOKEN_PREFIX + secrets.token_hex(32)
        tid = secrets.token_hex(4)
        while self.token(tid):
            tid = secrets.token_hex(4)
        now = int(time.time())
        t = Token(tid, token_hash(secret), key, models, RIGHTS.index(ceiling.lower()) if ceiling else None,
                  now + days * 86400 if days is not None else None, now, by)
        self.tokens.append(t)
        return secret, {"op": "create_token", "id": tid, "principal": key, "models": t.models,
                        "ceiling": RIGHTS[t.ceiling] if t.ceiling is not None else None,
                        "expires": iso_secs(t.expires) if t.expires is not None else None}

    def revoke_token(self, tid: str) -> dict:
        t = self.token(tid)
        if t is None:
            raise ValueError(f"There is no token '{tid}'.")
        self.tokens = [x for x in self.tokens if x.id != tid]
        return {"op": "revoke_token", "id": tid, "principal": t.principal}

    def rights(self, principal: str) -> "Rights":
        roles = next((p[1] for n, p in self.principals.items() if n.lower() == principal.lower()), [])
        admin = any(r.lower() == SERVER_ADMIN for r in roles)
        return Rights(admin, principal, roles, self, server_admin=admin)

    def token_rights(self, t: Token) -> "Rights":
        r = self.rights(t.principal)
        r.token, r.models = t.id, t.models
        r.ceiling = t.ceiling if t.ceiling is not None else ADMIN
        r.all = r.server_admin and r.models is None and r.ceiling == ADMIN
        return r


@dataclass
class Rights:
    all: bool
    principal: str
    roles: List[str] = field(default_factory=list)
    store: Optional[Store] = None
    server_admin: bool = False
    token: Optional[str] = None
    models: Optional[List[str]] = None
    ceiling: int = ADMIN

    def _cut(self, model: str, r: int) -> int:
        if self.models is not None and not any(normalise(m) == normalise(model) for m in self.models):
            return NONE
        return min(r, self.ceiling)

    def _mine(self, role: str, model: str) -> List[Grant]:
        return [g for g in (self.store.grants if self.store else []) if g.role.lower() == role.lower() and normalise(g.model) == normalise(model)]

    def model(self, model: str) -> int:
        if self.all:
            return ADMIN
        if self.server_admin:
            return self._cut(model, ADMIN)
        return self._cut(model, max((g.right for r in self.roles for g in self._mine(r, model) if g.cube is None), default=NONE))

    def cube(self, model: str, cube: str) -> int:
        """For each role, its cube grant if it has one (never above write), else its model grant;
        the highest across roles."""
        if self.all:
            return ADMIN
        if self.server_admin:
            return self._cut(model, ADMIN)
        best = NONE
        for role in self.roles:
            mine = self._mine(role, model)
            own = next((g for g in mine if g.cube is not None and normalise(g.cube) == normalise(cube)), None)
            r = min(own.right, WRITE) if own else max((g.right for g in mine if g.cube is None), default=NONE)
            best = max(best, r)
        return self._cut(model, best)

    def anywhere(self, model: str) -> int:
        if self.all:
            return ADMIN
        if self.server_admin:
            return self._cut(model, ADMIN)
        return self._cut(model, max((g.right for r in self.roles for g in self._mine(r, model)), default=NONE))

    def roles_in(self, model: str, cubes: List[str]) -> List[tuple]:
        """access.rs roles_in: the roles that count in a model's element and cell rights, each with
        the cubes it cannot read. A role with no right anywhere in the model is left out: it has
        no grants there, so counted it would be limited nowhere and open every element."""
        out = []
        for role in self.roles:
            one = Rights(self.all, self.principal, [role], self.store, self.server_admin, self.token, self.models, self.ceiling)
            if one.anywhere(model) >= READ:
                out.append((role, [c for c in cubes if not one.sees_cube(model, c)]))
        return out

    def sees_model(self, model: str) -> bool:
        return self.anywhere(model) >= READ

    def sees_cube(self, model: str, cube: str) -> bool:
        return self.cube(model, cube) >= READ


def everything(principal: str) -> Rights:
    return Rights(True, principal, server_admin=True)


def token_refused(problem: str) -> dict:
    return {"error": "TokenInvalid", "problem": f"This session's token cannot be used: {problem}.", "valid_options": [],
            "suggestion": "Ask a server admin for a new token (niisa token create, or create_token), and connect again with it."}


def load_for_change(folder: str) -> Store:
    path = store_path(folder)
    if not os.path.exists(path):
        return Store(roles=[SERVER_ADMIN, NOBODY])
    with open(path) as f:
        return Store.parse(f.read())


def change(folder: str, by: str, op) -> dict:
    """One change to the store, made and saved, logged (access.rs change). The first change, which
    turns access control on, keeps `by` as server admin (the user, Dec 29)."""
    before = load_for_change(folder)
    first = not os.path.exists(store_path(folder))
    after = Store.parse(json.dumps(before.to_json()))
    what = op(after)
    if first:
        after.keep_admin(by)
        if isinstance(what, dict):
            what["turned_on"] = {"server_admin": by, "note": f"Access control is now on for every model of this server: {by} is server admin, "
                                 "and a principal the store does not hold may do nothing."}
    os.makedirs(os.path.join(folder, "access"), exist_ok=True)
    line = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "by": by, "what": what,
            "before": before.to_json(), "after": after.to_json()}
    with open(os.path.join(folder, "access", "log.jsonl"), "a") as f:
        f.write(json.dumps(line) + "\n")
    tmp = store_path(folder) + ".tmp"
    with open(tmp, "w") as f:
        f.write(json.dumps(after.to_json(), indent=2))
    os.replace(tmp, store_path(folder))
    for p in (os.path.join(folder, "access"),):
        os.chmod(p, 0o700)
    for p in (store_path(folder), os.path.join(folder, "access", "log.jsonl")):
        os.chmod(p, 0o600)
    return what


def is_off(folder: str) -> bool:
    """A models folder with no store (and none lost): nothing is checked (access.rs is_off)."""
    log = os.path.join(folder, "access", "log.jsonl")
    return not os.path.exists(store_path(folder)) and not (os.path.exists(log) and os.path.getsize(log) > 0)


def turn_on(folder: str, admin: str) -> dict:
    """A store holding `admin` as server admin (access.rs turn_on)."""
    if os.path.exists(store_path(folder)):
        raise ValueError(f"Access control is already on: {store_path(folder)} exists.")
    return change(folder, admin, lambda st: st.set_principal(admin, None, "person"))


def denied(rights: Rights, problem: str) -> dict:
    return {"error": "AccessDenied", "problem": f"{problem} (principal '{rights.principal}').", "valid_options": [],
            "suggestion": "Ask a server admin to grant one of this principal's roles that right: niisa grant ROLE MODEL[/CUBE] RIGHT."}
