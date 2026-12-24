# SPDX-License-Identifier: AGPL-3.0-only
"""features.toml lists every tool, command, setting and switch niisa has, each with a tier:
a feature without one is left out of a release."""
import re
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
REGISTER = tomllib.loads((ROOT / "features.toml").read_text())
FEATURES = REGISTER.get("feature", [])
INTERNAL = REGISTER.get("internal", [])

TIERS = {"open"}
STATES = {"built", "part built", "in work", "designed", "planned", "idea"}
KINDS = {"test", "diagnostic", "way-back"}
ITEMS = ("tools", "commands", "settings", "env")


def in_code():
    src = ROOT / "engine" / "src"
    main = (src / "main.rs").read_text()
    commands = re.search(r"const COMMANDS: &\[&str\] = &\[(.*?)\];", main, re.S).group(1)
    compile_rs = (src / "compile.rs").read_text()
    settings = set(re.findall(r'\("(\w+)", [\d_]+\)', re.search(r"const SETTINGS[^=]*= \[(.*?)\];", compile_rs, re.S).group(1)))
    settings |= {"decimal"}  # a text setting, read beside SETTINGS
    env = set()
    for f in src.glob("*.rs"):
        env |= set(re.findall(r'"(NIISA_[A-Z0-9_]+)"', f.read_text()))
    return {
        "tools": set(re.findall(r"^### (\w+)$", (ROOT / "docs" / "tools.md").read_text(), re.M)),
        "commands": set(re.findall(r'"([a-z-]+)"', commands)),
        "settings": settings,
        "env": env,
    }


def listed():
    out = {k: [] for k in ITEMS}
    for entry in FEATURES + INTERNAL:
        for k in ITEMS:
            out[k] += entry.get(k, [])
    return out


def test_every_item_in_the_code_is_listed_once_and_nothing_else():
    code, reg = in_code(), listed()
    for k in ITEMS:
        assert code[k], f"found no {k} in the code: the test's patterns need updating"
        twice = sorted({x for x in reg[k] if reg[k].count(x) > 1})
        assert not twice, f"{k} listed more than once in features.toml: {twice}"
        missing = sorted(code[k] - set(reg[k]))
        assert not missing, f"{k} with no entry in features.toml (give each a tier): {missing}"
        stale = sorted(set(reg[k]) - code[k])
        assert not stale, f"{k} in features.toml that the code no longer has: {stale}"


def test_every_feature_has_a_tier_a_state_and_a_reason():
    names = [f["name"] for f in FEATURES] + [i["name"] for i in INTERNAL]
    assert len(names) == len(set(names)), "two entries share a name"
    for f in FEATURES:
        assert f.get("tier") in TIERS, f"{f['name']}: tier must be one of {sorted(TIERS)}"
        assert f.get("state") in STATES, f"{f['name']}: state must be one of {sorted(STATES)}"
        assert f.get("reason") in (1, 2, 3), f"{f['name']}: reason is 1-3"
        assert f.get("release", "ship") in ("ship", "leave-out"), f"{f['name']}: release is leave-out or absent"
    for i in INTERNAL:
        assert i.get("kind") in KINDS, f"{i['name']}: kind must be one of {sorted(KINDS)}"


def test_internal_switches_are_not_documented_for_users():
    docs = "\n".join(p.read_text() for p in [ROOT / "README.md", ROOT / "AGENTS.md", ROOT / "llms.txt"])
    for i in INTERNAL:
        names = i.get("env", []) + [f"niisa {c}" for c in i.get("commands", [])]
        shown = [n for n in names if re.search(rf"{re.escape(n)}\b", docs)]
        assert not shown, f"{i['kind']} switches in the README, AGENTS.md or llms.txt: {shown}"
