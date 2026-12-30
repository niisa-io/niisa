# SPDX-License-Identifier: AGPL-3.0-only
"""The Python client for the REST API (clients/python/niisa_client.py; the user Dec 29: one file,
the standard library only): every tool through call, its refusals as NiisaError, and the helpers
(models, read_cells, read_slice, write in a sandbox of its own, discarded on a refusal)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from test_http import Http, folder_with_tokens
from test_rights import SALES
from test_rust_engine import binary  # noqa: F401 (a fixture)

sys.path.insert(0, str(Path(__file__).parent.parent / "clients" / "python"))
from niisa_client import Client, NiisaError  # noqa: E402


def test_the_client(binary, tmp_path):  # noqa: F811
    folder, tokens = folder_with_tokens(binary, tmp_path / "models")
    s = Http(binary, folder)
    try:
        niisa = Client(s.url, tokens["fc"])  # the --http URL, ending in /mcp, is taken as it is
        assert niisa.models() == ["A"]
        assert {"describe_model", "write_cells", "read_slice"} <= set(niisa.tools()) and "create_token" not in niisa.tools()
        done = niisa.write("A", "Sales", [{"cell": SALES, "value": "7"}, {"cell": {**SALES, "Month": "Feb"}, "value": "5"}])
        assert done["version"] == 1
        assert [float(v) for v in niisa.read_cells("A", "Sales", [SALES, {**SALES, "Month": "Feb"}])] == [7, 5]
        grid = niisa.read_slice("A", "Sales", rows={"dimension": "Month"}, filter={"Product": "P00", "Measure": "Units"})
        assert "rows" in grid, grid
        # the flat table, every page (one row a page here)
        flat = niisa.table("A", "Sales", rows="Month", filter={"Product": "P00", "Measure": "Units"}, limit=1)
        assert sorted((r["Month"], float(r["value"])) for r in flat if r["Month"] != "Year") == [("Feb", 5), ("Jan", 7)], flat
        # a refusal raises, with niisa's problem and options; the write's sandbox is discarded
        with pytest.raises(NiisaError) as e:
            niisa.write("A", "Sales", [{"cell": SALES, "value": "1"}, {"cell": {**SALES, "Month": "Jnu"}, "value": "2"}])
        assert e.value.status == 400 and "Jnu" in e.value.problem and e.value.valid_options
        assert niisa.call("describe_model", model="A")["open_sandboxes"] == []
        assert float(niisa.read_cells("A", "Sales", [SALES])[0]) == 7  # nothing changed
        with pytest.raises(NiisaError) as e:
            Client(s.url, "niisa_pat_" + "0" * 64).models()
        assert e.value.status == 401
        with pytest.raises(NiisaError) as e:
            Client("http://127.0.0.1:9", tokens["fc"], retries=0).models()
        assert e.value.status == 0 and e.value.error == "Unreachable"
    finally:
        s.close()
