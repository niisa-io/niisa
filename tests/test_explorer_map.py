# SPDX-License-Identifier: AGPL-3.0-only
"""The Explorer's Map tab (roadmap 0.2 item 6, the user Dec 28): every model on the server as an
island, its cubes as blocks (height = rules), links as tracks the way the numbers flow, a square's
size from the model's memory. The drawing runs in node on made-up models (explorer_map.js); the
server part checks the calls the tab reads answer the Explorer with what it needs."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from test_explorer_trash import Served, models
from test_rust_engine import binary  # noqa: F401 (a fixture)

HERE = Path(__file__).parent
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def drawn():
    out = subprocess.run(["node", str(HERE / "explorer_map.js"), str(HERE.parent / "engine" / "src" / "ui.js")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_islands_tracks_and_what_a_caller_sees():
    d = drawn()
    small = d["small"]
    assert set(small["nodes"]) == {"Sales", "Finance", "Alone"}
    # The loop is drawn both ways; the link from a model not on the map is not, and is not named.
    assert sorted((l["a"], l["b"]) for l in small["links"]) == [("Finance", "Sales"), ("Sales", "Finance")]
    assert "Hidden HR" not in small["html"] and "Hidden HR" not in d["selected"]["html"]
    assert "1 link from a model not on this map" in d["selected"]["html"]
    # More memory, a wider square.
    assert small["nodes"]["Sales"]["w"] > small["nodes"]["Finance"]["w"] > small["nodes"]["Alone"]["w"]
    assert "Not linked to any model" in small["html"] and "Feed each other" in small["html"]
    for name, lay in d.items():
        if "html" in lay and "maptag" in lay["html"]:
            _no_label_covers_a_name(lay["html"], name)
    assert "No purpose written yet" in d["selected"]["html"]  # Finance has no description; none is made up
    for case in ("small", "many"):
        nodes = d[case]["nodes"]
        for n in nodes.values():
            assert all(math.isfinite(v) for v in n.values()), n
        for l in d[case]["links"]:
            assert len(l["pts"]) >= 2 and l["at"], l
        # Islands never sit on top of each other.
        ns = list(nodes.values())
        for i, a in enumerate(ns):
            for b in ns[i + 1:]:
                assert max(abs(a["x"] - b["x"]), abs(a["y"] - b["y"])) >= (a["w"] + b["w"]) / 2, (a, b)
    assert len(d["many"]["nodes"]) == 12 and len(d["many"]["links"]) == 11


def test_the_calls_the_map_reads(binary, tmp_path):  # noqa: F811
    models(binary, tmp_path)
    s = Served(binary, tmp_path, "--memory-only")
    try:
        info = s.ui("server_info")
        names = [m["name"] for m in info["models"]]
        assert set(names) == {"Gearshop", "HR"} and all("description" in m for m in info["models"])
        mem = s.ui("memory_info")["result"]
        assert {m["model"] for m in mem["models"]} == set(names) and all(m["total_bytes"] > 0 for m in mem["models"])
        gear = s.ui("describe_model", model="Gearshop")["result"]
        links = [c for c in gear["cubes"] if c["kind"] == "link"]
        assert links and all(c["of"].split("::")[0] == "HR" for c in links), links
        assert any(isinstance(r, str) for c in gear["cubes"] if c["kind"] == "model" for r in c["rules"])
    finally:
        s.close()

    js = (HERE.parent / "engine" / "src" / "ui.js").read_text()
    assert 'server: ["Connection", "Map", "Access", "Logs"]' in js and "drawMap(srv)" in js


def _no_label_covers_a_name(html, which):
    """A link label never sits on a model's name, at the map's least size (where labels are
    largest beside the drawing): boxes as drawn, about 4.6 px a letter plus padding, 40 px tall
    for a name and 26 px for a label."""
    import re
    W, H = (float(v) for v in re.search(r"aspect-ratio:(\d+) / (\d+)", html).groups())
    least = float(re.search(r"min-width:(\d+)px", html).group(1))
    px = lambda l, t: (float(l) / 100 * least, float(t) / 100 * least * H / W)
    names = [(*px(l, t), len(n)) for l, t, n in re.findall(r'class="maptag"[^>]*left:([\d.]+)%;top:([\d.]+)%[^>]*><b>([^<]*)</b>', html)]
    pills = [px(l, t) for l, t in re.findall(r'class="mappill"[^>]*left:([\d.]+)%;top:([\d.]+)%', html)]
    assert names and pills, which
    for x, y in pills:
        for nx, ny, n in names:
            assert not (abs(x - nx) < max(n * 4.6, 52) / 2 + 7 + 30 and abs(y - ny) < 20 + 13), (which, (x, y), (nx, ny, n))


@needs_node
def test_inside_a_model():
    """Inside Finance: its two cubes are the islands, a rule from Rates to PnL is a track of rules,
    Sales stands around them (feeding PnL through SalesAll, reading Rates through FX), and the link
    from a model the caller cannot see is counted, never named."""
    d = drawn()
    inside = d["inside"]
    assert inside["kind"] == {"PnL": "cube", "Rates": "cube", "Sales": "model"}, inside["kind"]
    tracks = sorted((l["a"], l["b"], l["rule"]) for l in inside["links"])
    assert tracks == [("Rates", "PnL", True), ("Rates", "Sales", False), ("Sales", "PnL", False)], tracks
    assert "Hidden HR" not in inside["html"] and "1 link from a model not on this map" in inside["html"]
    assert "Finance: 2 cubes, 3 rules" in inside["html"], inside["html"][:400]
    cube = d["insideCube"]["html"]
    assert "Cube in Finance" in cube and 'data-open="cube|@|Finance|PnL"' in cube and "[Fx] = Rates![]" in cube.replace("&#39;", "'")
    _no_label_covers_a_name(inside["html"], "inside")

