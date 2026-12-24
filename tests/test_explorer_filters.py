# SPDX-License-Identifier: AGPL-3.0-only
"""The Explorer's column filters (Elements view), as Excel's filter lists: column_values gives a
column's values with counts (given the other columns' filters); filter_elements gives the elements
whose attributes meet the filters (read_slice's where, contains included), name, type and level,
across the whole dimension, a page at a time, as the reference selects them."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import hand_built_model_dir
from test_ui_4c import post
from niisa_ref.api import Api, ApiError
from niisa_ref.data import load_model_dir

UI = Path(__file__).resolve().parent.parent / "engine/src/ui.js"


@pytest.fixture
def ui(binary, tmp_path):  # noqa: F811
    path = hand_built_model_dir(tmp_path / "m", None, False, attributes=True)
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    url = json.loads(proc.stdout.readline())["ui"]
    yield url.split("/?token=") + [path]
    proc.terminate()
    proc.wait(timeout=10)


def reference(path, where):
    m, data = load_model_dir(path)
    a = Api(m, data)
    r = a.read_slice("#_Entity", rows={"dimension": "Entity", "subset": "#_All", "where": where},
                     columns={"dimension": "#_Entity_", "subset": "#_All"}, include_empty=True, limit=200)
    return [x["row"] for x in r["rows"]]


@pytest.mark.parametrize("where", [{"Region": {"contains": "pa"}}, {"Region": "apac"}, {"Region": {"!=": "APAC"}},
                                   {"Code": {"contains": "E0"}}, {"Exclude FX": {">": "0"}}, {"Region": {"contains": "PA"}, "Code": {"contains": "nz"}}])
def test_filters_select_as_the_reference(ui, where):
    base, token, path = ui
    status, r = post(base, {"tool": "filter_elements", "arguments": {"dimension": "Entity", "where": where, "limit": 500}}, token)
    assert status == 200 and r["ok"], r
    want = reference(path, where)
    assert [e["name"] for e in r["result"]["elements"]] == want and r["result"]["total"] == len(want)
    assert all({"name", "children", "type", "level"} <= set(e) for e in r["result"]["elements"])


def test_filters_page_and_refuse(ui):
    base, token, path = ui
    where = {"Region": {"!=": "nowhere"}}  # every element, empty Regions included
    every = [e["name"] for e in post(base, {"tool": "filter_elements", "arguments": {"dimension": "Entity", "where": where, "limit": 500}}, token)[1]["result"]["elements"]]
    assert len(every) >= 3
    _, page = post(base, {"tool": "filter_elements", "arguments": {"dimension": "Entity", "where": where, "offset": 1, "limit": 2}}, token)
    assert [e["name"] for e in page["result"]["elements"]] == every[1:3] and page["result"]["total"] == len(every) and page["result"]["offset"] == 1
    for bad, word in [({"Exclude FX": {"contains": "1"}}, "cannot be compared with 'contains'"), ({"Region": {"contains": ""}}, "needs some text"),
                      ({"Nope": "x"}, "has no attribute 'Nope'")]:
        status, r = post(base, {"tool": "filter_elements", "arguments": {"dimension": "Entity", "where": bad}}, token)
        assert status == 200 and not r["ok"] and word in r["result"]["problem"], r
        with pytest.raises(ApiError, match=re.escape(word)):
            reference(path, bad)


def call(base, token, tool, **args):
    status, r = post(base, {"tool": tool, "arguments": {"dimension": "Entity", **args}}, token)
    assert status == 200
    return r


def test_a_columns_values_come_with_counts_and_blanks(ui):
    base, token, path = ui
    m, data = load_model_dir(path)
    a = Api(m, data)
    every = reference(path, {"Region": {"!=": "nowhere"}})
    for attr in ["Region", "Code", "Exclude FX"]:
        r = call(base, token, "column_values", column=attr)
        assert r["ok"], r
        got = r["result"]
        # every element counted once: under its value, or as a blank
        assert sum(v["count"] for v in got["values"]) + got["blanks"] == len(every) == got["elements"]
        for v in got["values"]:
            assert len(reference(path, {attr: v["value"]})) == v["count"], (attr, v)
    names = call(base, token, "column_values", column="@name")["result"]
    assert [v["value"] for v in names["values"]] == every and names["blanks"] == 0
    assert {v["value"]: v["count"] for v in call(base, token, "column_values", column="@type")["result"]["values"]} == {"number": 2, "total": 1}
    assert [v["value"] for v in call(base, token, "column_values", column="Region", search="PA")["result"]["values"]] == ["APAC"]


def test_a_columns_list_counts_what_the_other_filters_let_through(ui):
    base, token, _ = ui
    alone = call(base, token, "column_values", column="Region", type=["total"])["result"]
    assert alone["elements"] == 1 and sum(v["count"] for v in alone["values"]) + alone["blanks"] == 1
    # its own filter is left out of its list
    own = call(base, token, "column_values", column="Region", where={"Region": "APAC"})["result"]
    assert own["elements"] == 3


def test_filters_on_name_type_and_level(ui):
    base, token, path = ui
    names = lambda **k: [e["name"] for e in call(base, token, "filter_elements", **k)["result"]["elements"]]
    every = reference(path, {"Region": {"!=": "nowhere"}})
    assert names(element={"contains": "u0"}) == [n for n in every if "u0" in n.lower()]
    assert names(element={"in": ["nz01", "Group"]}) == [n for n in every if n.lower() in ("nz01", "group")]
    assert names(type=["total"]) == ["Group"] and names(level=["0"]) == [n for n in every if n != "Group"]
    both = names(level=["0"], where={"Region": {"in": ["APAC", None]}})
    assert both == [n for n in reference(path, {"Region": {"in": ["APAC", None]}}) if n != "Group"]
    for bad, word in [(dict(element={"x": 1}), "not understood"), (dict(type="total"), "must be a list")]:
        r = call(base, token, "filter_elements", **bad)
        assert not r["ok"] and word in r["result"]["problem"], r
    r = call(base, token, "column_values", column="Nope")
    assert not r["ok"] and "has no attribute 'Nope'" in r["result"]["problem"]


def test_every_heading_has_a_funnel():
    src = UI.read_text()
    assert 'data-fcol="${esc(col)}"' in src and "column_values" in src and "colfilter" not in src


def test_a_subset_is_read_from_the_dimension_alone(binary, tmp_path):  # noqa: F811
    """A dimension no cube uses has subsets too: subset_elements reads them without a cube."""
    path = tmp_path / "lonely"
    path.mkdir()
    (path / "model.json").write_text(json.dumps({
        "format": 1, "name": "lonely", "cubes": [],
        "dimensions": [{"name": "Account", "hierarchies": {"P&L": ["EBIT", "  Revenue", "    Product Sales", "    Services", "  -Costs"]},
                        "subsets": {"Revenue lines": {"hierarchy": {"below": "Revenue", "leaves": True}}}}]}))
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")
        got = lambda s, **k: post(base, {"tool": "subset_elements", "arguments": {"dimension": "Account", "subset": s, **k}}, token)[1]
        r = got("Revenue lines")
        assert r["ok"] and [e["name"] for e in r["result"]["elements"]] == ["Product Sales", "Services"] and r["result"]["total"] == 2
        r = got("#_Leaves", offset=1, limit=1)
        assert [e["name"] for e in r["result"]["elements"]] == ["Services"] and r["result"]["total"] == 3
        r = got("Nope")
        assert not r["ok"] and "Nope" in r["result"]["problem"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_the_tree_caret_toggles_in_one_click():
    src = UI.read_text()
    assert 'ev.target.closest(".caret")' in src


def test_the_pivot_freezes_headings_and_has_a_row_edge():
    src, css = UI.read_text(), (UI.parent / "ui.css").read_text()
    assert 'id="pv-edge"' in src and "fitGrid" in src and "pv.widths" in src
    assert "table.pv thead { position: sticky; top: 0;" in css and "table.pv tbody th { position: sticky;" in css


def test_the_pivot_scrolls_the_page_first_and_keeps_an_opened_row_in_place():
    src, css = UI.read_text(), (UI.parent / "ui.css").read_text()
    # the grid is at most the window's height; a wheel moves the page until the grid reaches the top
    assert ".gridbox.pvbox { overflow: auto; max-height: calc(100vh - 16px); }" in css
    assert "box.style.maxHeight" not in src
    assert 'pageFirst($("#pv-box"));' in src and "function pageFirst(box)" in src and "{passive: false}" in src
    # opening a total keeps its row on screen and shows its children; the selected cell survives a redraw
    assert "keepRow(tr.dataset.rk, grid)" in src and 'data-rk="${esc(keyOf(row.r))}"' in src
    assert "picked = {r: td.parentElement.dataset.rk" in src and "td.classList.add(\"sel\"); break;" in src


def test_the_pivot_sorts_within_the_outline_by_column_names_and_forgets_the_sort():
    src = UI.read_text()
    # sorted siblings under each total; the sort names its column by element names, not its place
    assert "const tree = (rows, k) =>" in src and "page = tree(page, 0);" in src
    assert 'keyOf(colsT[+s.dataset.sort])' in src and "colsT.some((col) => keyOf(col) === pv.sort.col)" in src
    # shown above the grid with a clear button; never saved, cleared by Refresh
    assert 'data-sort="clear"' in src and 'const {key, area, sort, ...keep} = pv;' in src
    assert "page: 0, sort: null} : fresh;" in src and "for (const pv of Object.values(pivots)) pv.sort = null;" in src


def test_a_dimensions_elements_freeze_their_headings_and_the_element_column_drags():
    src, css = UI.read_text(), (UI.parent / "ui.css").read_text()
    assert 'class="gridbox elbox" id="el-box"' in src and "pageFirst(box);" in src
    assert ".gridbox.elbox { overflow: auto; max-height: calc(100vh - 16px); }" in css
    assert ".elbox table.list tr:first-child th { position: sticky; top: 0;" in css
    assert ".elbox table.list tr > :first-child:not([colspan]) { position: sticky; left: 0;" in css
    # the Element column's edge drags, kept per dimension; double-click fits it again
    assert 'id="el-edge"' in src and "const widthKey = `elwidth." in src and "store.set(widthKey, elWidth)" in src


def test_every_new_element_view_starts_with_no_filters():
    """Clicking an attribute on the Attributes tab opened the Elements tab with a state made without
    filters, and it failed with "Cannot convert undefined or null to object" (the user, Dec 4,
    niisa-asset's Cost Centre). Every place that makes the Elements view's state gives it filters."""
    made = re.findall(r"etree = \{[^;]*\};", UI.read_text())
    assert len(made) >= 2 and all("filters: {}" in m and "filtered: null" in m for m in made), made
