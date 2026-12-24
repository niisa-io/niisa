# SPDX-License-Identifier: AGPL-3.0-only
"""The Explorer marks a weight other than 1 under its parent (Elements tree, pivot headers, the
element picker) with a badge after the name: × −1 in red, × 0 grey, × 0.5 plain. A total with
weight -1 (All Orders without Online) shows it too, beside its Σ."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parent.parent / "engine/src/ui.js"


def badges(weights):
    src = UI.read_text()
    esc = re.search(r"^const esc = .*$", src, re.M).group(0)
    wb = re.search(r"^const wbadge = \(w\) => \{.*?^\};", src, re.M | re.S).group(0)
    js = f"{esc}\n{wb}\nconsole.log(JSON.stringify({json.dumps(weights)}.map(wbadge)));"
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True, timeout=30).stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_weights_other_than_one_get_a_badge():
    out = badges([1, "1", None, -1, "-1", 0, "0.5", 2, "-0.25"])
    assert out[:3] == ["", "", ""]
    assert all('class="wbadge neg"' in b and "× −1" in b for b in out[3:5])
    assert 'class="wbadge zero"' in out[5] and "× 0" in out[5]
    assert 'class="wbadge"' in out[6] and "× 0.5" in out[6] and "× 2" in out[7]
    assert "neg" in out[8] and "× −0.25" in out[8]


def test_every_view_that_shows_a_weight_uses_the_badge():
    src = UI.read_text()
    assert src.count("wbadge(l.e.weight)") == 1  # Elements tree, totals included
    assert src.count("wbadge(x.weight)") == 4  # pivot column headers (2), row headers, the element picker
    assert 'String(x.weight) === "-1"' not in src
