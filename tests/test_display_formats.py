# SPDX-License-Identifier: AGPL-3.0-only
"""Display formats, build step 1 (docs/display-formats.md): an element's `format` and a cube's
`default_format` in the model, the format language checked when saved (a model document, or
set_metadata in a sandbox), and a format refused on a dimension no cube takes types and formats
from. Both engines alike; formats survive a commit, a restart and a checkpoint."""

from __future__ import annotations

import copy
import json
import subprocess

import pytest

from niisa_ref.formats import format_problem
from test_rust_compile import compiler, model_doc_1, python, rust  # noqa: F401 (compiler is a fixture)
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir  # the payroll model, no type_dimensions
from test_rust_server import check_parity

TAKEN = ["0", "0.00", "#,##0", "#,##0.00", "0.0%", "$#,##0", '#,##0 "FTE"', "#,##0;(#,##0)", "-0.0%", '"a;b" 0', "0.0000000000"]
REFUSED = ["", "#", "#,#0", "0.", "00", "0,000", "0%%", "0 0", "abc", "0;0;0", "0;", '"x', "0.00000000000", "0.0E+0", "0" * 65]
EL = {"dimension": "Payroll Measure", "element": "FTE"}


def test_the_language():
    """The same lists as engine/src/formats.rs's unit tests."""
    assert [f for f in TAKEN if format_problem(f)] == []
    assert [f for f in REFUSED if not format_problem(f)] == []


def with_formats(account=None, measure=None, default=None):
    doc = model_doc_1()
    for d in doc["dimensions"]:
        if d["name"] == "Account" and account is not None:
            d["elements"]["Margin %"]["format"] = account
        if d["name"] == "Measure" and measure is not None:
            d["elements"]["Local Amt"]["format"] = measure
    if default is not None:
        doc["cubes"][0]["default_format"] = default
    return doc


DOCS = {
    "formats taken": with_formats("0.0%", "#,##0", "#,##0.00"),
    "a null format is none": with_formats(None, None, None),
    "element format refused": with_formats("0.0E+0"),
    "element format not text": with_formats(41),
    "default format refused": with_formats(default="0;0;0"),
    "default format not text": with_formats(default=["#,##0"]),
    "quote not closed": with_formats(measure='#,##0 "FTE'),
}


@pytest.mark.parametrize("name", list(DOCS))
def test_model_documents_alike(compiler, tmp_path, name):  # noqa: F811
    expected = python(DOCS[name])
    assert ("error" in expected) == ("refused" in name or "not text" in name or "not closed" in name), expected
    assert rust(compiler, DOCS[name], tmp_path) == expected


def meta(sandbox, **a):
    return ("set_metadata", {"sandbox": sandbox, **a})


def document(sandbox=None):
    return ("describe_model", {"document": True, **({"sandbox": sandbox} if sandbox else {})})


def calls():
    return [
        ("create_sandbox", {"name": "w"}),
        meta("w", **EL, format="#,##0.0"),                                    # refused: no cube takes formats from Payroll Measure
        meta("w", cube="Payroll", default_format="#,##0.00"),                 # a cube's default needs no type dimension
        meta("w", cube="Payroll", default_format="0.0E+0"),                   # refused: the language
        meta("w", cube="Payroll", default_format=3),                          # refused: not text
        meta("w", dimension="Payroll Measure", format="0"),                   # refused: not on a dimension
        meta("w", **EL, default_format="0"),                                  # refused: a cube's
        meta("w", cube="Payroll", type_dimensions=["Payroll Measure"]),
        meta("w", **EL, format="#,##0.0"),
        meta("w", **EL, format="0;0;0"),                                      # refused
        meta("w", **EL, format='0 "FTE'),                                     # refused
        document("w"), ("diff_sandbox", {"sandbox": "w"}),
        ("commit_sandbox", {"sandbox": "w"}),
        document(),
        ("create_sandbox", {"name": "clear"}),
        meta("clear", **EL, format=""),                                       # cleared
        meta("clear", cube="Payroll", default_format=""),
        document("clear"),
        ("discard_sandbox", {"sandbox": "clear"}),
        document(),
    ]


def run_reference(path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(path)
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    return out


def formats(doc):
    payroll = next(c for c in doc["cubes"] if c["name"] == "Payroll")
    measure = next(d for d in doc["dimensions"] if d["name"] == "Payroll Measure")
    return payroll.get("default_format"), (measure.get("elements") or {}).get("FTE", {}).get("format")


def test_reference_answers(tmp_path):
    out = run_reference(model_dir(tmp_path / "m"))
    errors = [i for i, (e, _) in enumerate(out) if e]
    assert errors == [1, 3, 4, 5, 6, 9, 10], [(i, out[i][1].get("problem")) for i in errors]
    assert "No cube takes formats from 'Payroll Measure': 'Payroll' uses it" in out[1][1]["problem"]
    assert out[1][1]["valid_options"] == ["Payroll"]
    assert "0.0E+0" in out[3][1]["problem"] and "#,##0" in out[3][1]["valid_options"]
    assert "cannot be set on the dimension" in out[5][1]["problem"]
    assert formats(out[11][1]["document"]) == ("#,##0.00", "#,##0.0")
    assert formats(out[14][1]["document"]) == ("#,##0.00", "#,##0.0")  # committed
    assert formats(out[18][1]["document"]) == (None, None)  # cleared in the sandbox
    assert formats(out[20][1]["document"]) == ("#,##0.00", "#,##0.0")  # the sandbox discarded


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def test_a_whole_document_applied_alike(binary, tmp_path):  # noqa: F811
    """apply_model_document turns a format change into set_metadata, as for a description."""
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    d = model_dir(tmp_path / "m")
    api = Api(*load_model_dir(d))
    doc = copy.deepcopy(api.describe_model(document=True)["document"])
    payroll = next(c for c in doc["cubes"] if c["name"] == "Payroll")
    payroll["type_dimensions"] = ["Payroll Measure"]
    payroll["default_format"] = "#,##0"
    gone = copy.deepcopy(doc)
    next(c for c in gone["cubes"] if c["name"] == "Payroll").pop("default_format")
    check_parity(binary, d, [
        ("create_sandbox", {"name": "a"}),
        ("apply_model_document", {"sandbox": "a", "document": doc}),
        document("a"),
        ("apply_model_document", {"sandbox": "a", "document": gone}),
        document("a"),
    ], guard=False)


def test_formats_survive_a_restart(binary, tmp_path):  # noqa: F811
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def run(server, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        for tool, args in calls()[:14]:
            run(s, tool, args)
    finally:
        s.close()
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            tool, args = document()
            assert formats(run(s, tool, args)["document"]) == ("#,##0.00", "#,##0.0")
        finally:
            s.close()
