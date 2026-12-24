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
