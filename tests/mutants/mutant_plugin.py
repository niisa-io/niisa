# SPDX-License-Identifier: AGPL-3.0-only
"""Pytest plugin: injects one deliberate bug into IncrementalEngine, chosen by the MUTANT env var."""
import os
from niisa_ref import incremental as inc

E = inc.IncrementalEngine
orig_schedule = E._schedule_dependents
orig_drain = E._drain
m = os.environ.get("MUTANT")

if m == "stale_cache":            # never invalidate cached ratios
    E._still_valid = lambda self, entry: True
elif m == "no_delta":             # stored totals never updated after first read
    E._push_delta = lambda self, cube, coord, delta: None
elif m == "exact_match_only":     # a rule reading a total misses changes to leaves under it
    def sched(self, changed_cube, c):
        saved = self.refs_into
        self.refs_into = {k: [(cu, r, ref, d) for cu, r, ref, d in v
                              if all(ref.cube.dims[p].is_leaf(e) for p, e in ref.overrides.items())]
                          for k, v in saved.items()}
        try:
            orig_schedule(self, changed_cube, c)
        finally:
            self.refs_into = saved
    E._schedule_dependents = sched
elif m == "no_cross_cube":        # FX rate changes are not propagated
    def sched(self, changed_cube, c):
        saved = self.refs_into
        self.refs_into = {k: [(cu, r, ref, d) for cu, r, ref, d in v if ref.same_cube] for k, v in saved.items()}
        try:
            orig_schedule(self, changed_cube, c)
        finally:
            self.refs_into = saved
    E._schedule_dependents = sched
elif m == "drop_empty_rule_cells":   # forget a rule cell as soon as its value is empty
    def set_leaf(self, cube, coord, new, _orig=E._set_leaf):
        if new is None:
            rule = self._winning(cube, coord)
            if rule is not None:
                self.rule_cells[(cube.name, rule.name)].discard(coord)
        _orig(self, cube, coord, new)
    E._set_leaf = set_leaf
elif m == "no_nested_footprint":   # a cached ratio forgets what the ratios it read depended on
    def cached(self, cube, coord, rule):
        entry = self.cached[cube.name].get(coord)
        if entry is not None and self._still_valid(entry):
            return entry.value
        self._frames.append(set())
        try:
            value = inc.coerce(self._eval(rule.expr, cube, coord), cube.cell_type(coord))
        finally:
            footprint = frozenset(self._frames.pop())
        self.cached[cube.name][coord] = inc._Cached(value, self.seq, footprint)
        return value
    E._cached_rule_value = cached
