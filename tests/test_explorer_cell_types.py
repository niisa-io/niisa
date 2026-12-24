# SPDX-License-Identifier: AGPL-3.0-only
"""Cell properties names each element's type (the user, Nov 30): consolidated, numeric or string."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


def test_each_element_is_named_consolidated_numeric_or_string():
    if not shutil.which("node"):
        pytest.skip("needs node")
    here = Path(__file__).parent
    out = subprocess.run(["node", str(here / "explorer_element_types.js"), str(here.parent / "engine/src/ui.js")],
                         capture_output=True, text=True, timeout=60, check=True)
    got = json.loads(out.stdout)
    assert got == {"Account": ["consolidated", "3 children"], "Measure": ["string", "type text"],
                   "Month": ["numeric", "a leaf"], "Rate": ["numeric", "type fixed(4)"]}
    ui = (here.parent / "engine/src/ui.js").read_text()
    assert 'data-etype="${esc(k)}"' in ui and "elementTypes(srv, here.model, e.cell, body);" in ui  # wired into the Cell row


def test_packages_are_on_the_tree_menus():
    """Right-click the server: import a package; right-click a model: export it (the user, Nov 30)."""
    ui = (Path(__file__).parent.parent / "engine/src/ui.js").read_text()
    assert '["⤒ Import a model package…", () => packageImportDialog(srv)]' in ui
    assert '["⤓ Export as a model package…", () => packageDialog(srv, p.model)]' in ui


def test_models_are_listed_alphabetically():
    """The Explorer sorts a server's models by name as server_info arrives (the user, Nov 30):
    case and accents aside, numbers in number order."""
    if not shutil.which("node"):
        pytest.skip("needs node")
    ui = (Path(__file__).parent.parent / "engine/src/ui.js").read_text()
    line = next(l for l in ui.splitlines() if "const byName = " in l).strip()
    assert 'if (tool === "server_info" && Array.isArray(j.models)) j.models.sort(byName);' in ui
    js = line + '\nconsole.log(JSON.stringify([{name: "niisa-sales"}, {name: "Gearshop"}, {name: "demo"}, {name: "Model 10"}, {name: "Model 9"}, {name: "niisa-finance"}].sort(byName).map((m) => m.name)));'
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=60, check=True)
    assert json.loads(out.stdout) == ["demo", "Gearshop", "Model 9", "Model 10", "niisa-finance", "niisa-sales"]
