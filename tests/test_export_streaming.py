# SPDX-License-Identifier: AGPL-3.0-only
"""export of a cube written row by row (Dec 6): a full-size export (Monthly Sales, ~100M cells) held
the whole table and its text in memory, reached all 23 GB of the machine and the server died. The
Rust server now names one row at a time and writes it to the file (or to the text, up to the inline
limit, counting the rest), from the cube's packed keys. The rows, their order and the answers are
the reference's: numbers and text cells interleaved in coordinate order, quoting, inputs where rules stet, the
inline limit, and the file written whole under its name (no partial file left).

Not here: rule_values on a cube whose rules calculate leaf cells nothing is stored in. The
reference lists those results; Rust lists values only where cells are stored (found Dec 6, open,
on main before this change too)."""

from __future__ import annotations

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, export_dir, hand_built_model_dir, py_handle, same

ROWS, COLS = 120, 100  # 12,000 cells: past the 10,000 rows an export gives as text


@pytest.fixture
def setup(tmp_path, monkeypatch):
    d = hand_built_model_dir(tmp_path / "m", text=True, attributes=True)
    imp = tmp_path / "import"
    imp.mkdir()
    monkeypatch.setenv("NIISA_IMPORT_DIR", str(imp))
    lines = ["Row,Col,value"] + [f"R{r},C{c},{(r * COLS + c) % 997 - 300}.{c % 99 + 1:02d}" for r in range(ROWS) for c in range(COLS)]
    (imp / "big.csv").write_text("\n".join(lines) + "\n")
    return d, imp


def dimension(name, prefix, n):
    return {"name": name, "description": "test", "hierarchies": {name: [f"All {name}"] + [f"  {prefix}{i}" for i in range(n)]}}


def calls():
    file_calls = [("export", {"what": "cube", "name": "Big", "file": "big_out.csv"}),
                  ("export", {"what": "cube", "name": "Finance", "file": "fin.csv"}),
                  ("export", {"what": "attributes", "name": "Entity", "file": "attrs.txt"}),
                  ("export", {"what": "dimension", "name": "Row", "file": "rows.csv"})]
    return [("create_sandbox", {}),
            ("add_dimension", {"sandbox": "sb1", "dimension": dimension("Row", "R", ROWS)}),
            ("add_dimension", {"sandbox": "sb1", "dimension": dimension("Col", "C", COLS)}),
            ("add_cube", {"sandbox": "sb1", "cube": {"name": "Big", "dimensions": ["Row", "Col"]}}),
            ("commit_sandbox", {"sandbox": "sb1"}),
            ("load_data", {"cube": "Big", "file": "big.csv"}),  # straight into the base
            ("export", {"what": "cube", "name": "Big"}),  # refused: 12,000 rows, counted, not built
            ("export", {"what": "cube", "name": "Finance"}),
            ("export", {"what": "attributes", "name": "Entity"})] + file_calls


def test_rust_writes_what_the_reference_writes(binary, setup):  # noqa: F811
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    d, imp = setup
    py = mcp_server.Server(Api(*load_model_dir(d)))
    rust = RustServer(binary, export_dir(d))
    try:
        for i, (tool, args) in enumerate(calls()):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected = py_handle(py, message)
            written = (imp / args["file"]).read_bytes() if "file" in args and tool == "export" else None
            if written is not None:
                (imp / args["file"]).unlink()
            got = rust.handle(message)
            same(expected, got)
            if written is not None:
                assert (imp / args["file"]).read_bytes() == written, args["file"]
        assert not [p.name for p in imp.iterdir() if p.name.startswith(".")], "a partial file was left"
        big = (imp / "big_out.csv").read_text().splitlines()
        assert len(big) == ROWS * COLS + 1 and big[0] == "Row,Col,value" and big[1].startswith("R0,C0,"), big[:2]
    finally:
        rust.close()
