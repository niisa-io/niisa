# SPDX-License-Identifier: AGPL-3.0-only
"""A rule naming a long element list compiles quickly (Nov 28): each item of a list tries the
longest comma-joined run first, and every failed try ranked all of the dimension's names for a
suggestion, thousands of times per compile (niisa-retail's week lists: 9 s per structure change,
70 s to start). Measured by the Rust compiler on 2,000 elements and a 400-element list."""

import json
import subprocess
import time

from test_rust_engine import binary  # noqa: F401 (a fixture)


def test_a_long_element_list_compiles_quickly(binary, tmp_path):  # noqa: F811
    items = [f"I{i:04d}" for i in range(2000)]
    listed = ", ".join(items[:400])
    doc = {"format": 1, "name": "lists",
           "dimensions": [{"name": "Item", "hierarchies": {"Main": ["All"] + [f"  {i}" for i in items]}},
                          {"name": "Measure", "hierarchies": {"M": ["Both", "  A", "  B"]}}],
           "cubes": [{"name": "C", "dimensions": ["Item", "Measure"], "default_type": "fixed(2)",
                      "rules": [f"rule twice for leaves: [Measure:B, Item:{{{listed}}}] = [Measure:A] * 2"]}]}
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "model.json").write_text(json.dumps(doc))
    t = time.time()
    r = subprocess.run([str(binary), "compile", str(tmp_path / "m"), "--out", str(tmp_path / "e")], capture_output=True, text=True)
    took = time.time() - t
    assert r.returncode == 0, r.stderr[-2000:]
    assert took < 2.0, f"compiling took {took:.1f} s"
