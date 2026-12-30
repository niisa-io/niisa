# SPDX-License-Identifier: AGPL-3.0-only
"""A click handler finds what was clicked with closest("[data-x]"), which also matches the page
around it: an attribute the page sets on #main or #pane must not be one a handler looks for
(Nov 30: #main's data-page made every click on a grid value turn the grid to page NaN, and the
values disappeared)."""

from __future__ import annotations

import re
from pathlib import Path

UI = Path(__file__).resolve().parent.parent / "engine/src/ui.js"


def kebab(name: str) -> str:
    return re.sub(r"[A-Z]", lambda m: "-" + m.group(0).lower(), name)


def test_the_page_sets_no_attribute_a_click_handler_looks_for():
    src = UI.read_text()
    on_page = {kebab(n) for n in re.findall(r"\b(?:main|pane)\.dataset\.(\w+)\s*=", src)}
    on_page |= set(re.findall(r'id="(?:main|pane)"[^>]*\bdata-([\w-]+)', src))
    looked_for = set(re.findall(r'closest\("\[data-([\w-]+)[\]=]', src))
    assert on_page, "the page's own attributes were not found: update this test"
    assert not on_page & looked_for, f"#main or #pane carries data-{sorted(on_page & looked_for)}, which a click handler finds"


def test_a_click_on_a_grid_value_is_not_a_page_turn():
    src = UI.read_text()
    assert 'closest("#pv-pages [data-page]")' in src


def test_full_view_keeps_the_breadcrumb_and_ends_with_its_page():
    """The user, Dec 29: full view hid the breadcrumb and the sidebar, and stayed on after leaving
    the page, with the sidebar button doing nothing."""
    css = (UI.parent / "ui.css").read_text()
    hidden = next(line for line in css.splitlines() if line.startswith("body.maxed nav.tree"))
    assert ".crumbs" not in hidden and "nav.tree" in hidden
    src = UI.read_text()
    assert "if (leaveFullView())" in src  # the sidebar button leaves full view
    assert 'state.maximised && main.dataset.shown && main.dataset.shown !==' in src  # another page or tab leaves it


def test_the_picker_shows_what_is_on_the_grid_and_can_keep_only_new_ticks():
    """The user, Dec 29: a reopened picker hid the element on the grid inside a closed total, and
    new ticks were added to it. Now it lists them at the top, opens the path to them, and offers
    Add (with them) and Keep only (just this visit's ticks)."""
    src = UI.read_text()
    assert 'data-w="keep"' in src and 'data-w="done"' in src and ">Add</button>" in src
    assert 'o.onApply([...chosen].filter((n) => fresh.has(n)))' in src
    assert "On the grid (" in src and "data-ungrid" in src
    assert "for (const name of onGrid.slice(0, 5))" in src
