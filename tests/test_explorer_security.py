# SPDX-License-Identifier: AGPL-3.0-only
"""The Explorer's Security tab (roadmap 0.2 item 4, the user Dec 28: "yes add it"): read only, per
model, the grants per dimension, the rights rules per cube, and a view as a role (check_rights).
The page reads them with describe_model (document), access_info and check_rights; this checks those
calls answer the Explorer, and that the page's code knows the tab."""

from __future__ import annotations

from pathlib import Path

from test_rights import Served, cli, model_folder
from test_rust_engine import binary  # noqa: F401 (a fixture)

GRID_SEEN: list = []


def test_security_tab_reads(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin", "--kind", "person")
    cli(binary, folder, "principal", "ana", "--role", "planners")
    cli(binary, folder, "grant", "planners", "A", "write")
    s = Served(binary, folder)
    try:
        boss = s.agent("boss")
        assert not boss("create_sandbox", model="A", name="g")[1]
        for g in ({"element": "Jan", "right": "write"}, {"element": "Feb", "right": "read"}):
            body, bad = boss("save_grant", model="A", sandbox="g", dimension="Month", role="planners", **g)
            assert not bad, body
        body, bad = boss("save_rights", model="A", sandbox="g", role="planners", cube="Sales", rule='"read"', slice={"Month": "Feb"}, deciders=["closers"])
        assert not bad, body
        body, bad = boss("commit_sandbox", model="A", sandbox="g")
        assert not bad, body

        doc = s.ui("describe_model", model="A", document=True)["document"]
        month = next(d for d in doc["dimensions"] if d["name"] == "Month")
        assert {(g["role"], g["element"], g["right"]) for g in month["grants"]} == {("planners", "Jan", "write"), ("planners", "Feb", "read")}
        assert doc["rights"][0]["deciders"] == ["closers"]
        summary = s.ui("describe_model", model="A")
        assert summary["rights"][0]["role"] == "planners" and summary["rights"][0]["cube"] == "Sales" and "varies_over" in summary["rights"][0]
        assert "planners" in s.ui("access_info")["access"]["roles"]

        top = [e["name"] for e in s.ui("dimension_children", model="A", dimension="Month", limit=200)["elements"]]
        top += [e["name"] for t in top for e in s.ui("dimension_children", model="A", dimension="Month", parent=t, limit=200)["elements"]]
        view = s.ui("check_rights", model="A", dimension="Month", roles=["planners", "nobody"], elements=top)
        planners, nobody = view["roles"]
        assert planners["limited"] and not nobody["limited"]
        rights = {e["element"]: e["right"] for e in planners["elements"]}
        assert rights["Jan"] == "write" and rights["Feb"] == "read", rights

        # the grid shaded by a role's right: 2 write, 1 read only, 0 none, per cell
        months = ["Year", "Jan", "Feb", "Mar"]
        grid = s.ui("rights_grid", model="A", cube="Sales", role="planners", rows={"dimension": "Month", "elements": months},
                    columns={"dimension": "Measure", "elements": ["Units", "Price"]})
        GRID_SEEN.append(grid)
        levels = dict(zip(grid["rows"]["elements"], grid["levels"]))
        assert levels["Jan"] == [2, 2] and levels["Feb"] == [1, 1] and levels["Mar"] == [0, 0], grid
        assert grid["slice"] == {"Product": "All Products"}
        # the same as the role's own calls: ana (planners) writes Jan, reads Feb only, cannot name Mar
        ana = s.agent("ana")
        assert not ana("create_sandbox", model="A", name="a")[1]
        cell = {"Product": "All Products", "Measure": "Units"}
        for m, level in (("Jan", 2), ("Feb", 1), ("Mar", 0)):
            body, bad = ana("read_cells", model="A", cube="Sales", cells=[{**cell, "Month": m}])
            assert bad == (level == 0), (m, body)
        # a role with read only on the model: no cell above read only
        cli(binary, folder, "grant", "viewers", "A", "read")
        view = s.ui("rights_grid", model="A", cube="Sales", role="viewers", rows={"dimension": "Month", "elements": months},
                    columns={"dimension": "Measure", "elements": ["Units"]})
        assert view["levels"] == [[1]] * 4, view
        # a role with no right on the model: none
        none = s.ui("rights_grid", model="A", cube="Sales", role="nobody", rows={"dimension": "Month", "elements": months},
                    columns={"dimension": "Measure", "elements": ["Units"]})
        assert none["levels"] == [[0]] * 4, none
    finally:
        s.stop()

    js = (Path(__file__).parent.parent / "engine" / "src" / "ui.js").read_text()
    assert '"Security"' in js and "async function drawSecurity" in js and '"check_rights"' in js and '"rights_grid"' in js
