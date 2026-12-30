# SPDX-License-Identifier: AGPL-3.0-only
"""Every example body in docs/rest-api.md (scripts/rest_calls.py), sent to a server in the page's
order on the sample model Hockey Stick, and the page's ways to read dimensions and attributes."""

from __future__ import annotations

import csv
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

from test_http import Http
from test_rest import rest
from test_rest_table import get
from test_rights import cli
from test_rust_engine import binary  # noqa: F401 (a fixture)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from rest_calls import CALLS, M  # noqa: E402
from tools_doc import GROUPS  # noqa: E402


def test_every_documented_call(binary, tmp_path):  # noqa: F811
    folder = tmp_path / "models"
    model = folder / M
    shutil.copytree(ROOT / "examples" / "hockey-stick", model)
    subprocess.run([str(binary), "compile", str(model)], check=True, capture_output=True)
    (model / "import").mkdir()
    shutil.copy(model / "data" / "Sales.csv", model / "import" / "sales.csv")
    (model / "import" / "stock.csv").write_text("Product,Time,value\nRun Rate 30L,Mar-27,40\n")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    token = cli(binary, folder, "token", "create", "--principal", "boss")["token"]
    s = Http(binary, folder)

    def call(tool, body):
        status, answer = rest(s, "POST", f"/v1/tools/{tool}", body, token=token)
        return status, answer

    try:
        is_open, token_id, failed = False, None, {}
        for tool in [n for _, names in GROUPS for n in names]:
            body = dict(CALLS[tool][1])
            if body.get("sandbox") == "plan" and not is_open:
                assert call("create_sandbox", {"model": M, "name": "plan"})[0] == 200
                is_open = True
            if tool == "revoke_token":
                body["id"] = token_id
            if tool == "apply_model_document":  # the page shortens the document
                body["document"] = call("describe_model", {"model": M, "sandbox": "plan", "document": True})[1]["document"]
                body["document"]["description"] = "Changed"
            status, answer = call(tool, body)
            if status != 200:
                failed[tool] = answer
            if tool == "create_sandbox":
                is_open = True
            if tool in ("commit_sandbox", "discard_sandbox"):
                is_open = False
            if tool == "copy_to_model" and status == 200:  # a model with an open sandbox is not deleted
                assert call("discard_sandbox", {"model": "Plan 2027", "sandbox": answer["sandbox"]})[0] == 200
            if tool == "create_token" and status == 200:
                token_id = answer["id"]
        assert not failed, json.dumps(failed, indent=1)

        # Dimensions, hierarchies and attributes
        text = call("export", {"model": M, "what": "dimension", "name": "Product"})[1]["content"]
        assert text.startswith("element,parent,weight,type\nAll Products,,,total\nTents,All Products,1,total\n")
        assert "Stretch Target 2P,Tents,1,numeric\n" in text
        status, _, body = get(s, "/v1/models/Hockey%20Stick/cubes/%23_Product/table?rows=Product&rows.subset=%23_All"
                                 "&columns=%23_Product_&shape=wide&format=csv", token)
        rows = list(csv.DictReader(io.StringIO(body)))
        assert status == 200 and len(rows) == 16
        assert {"Code", "Category", "Unit Cost"} <= set(rows[0]) and rows[1]["Code"] == "CAT-T"
    finally:
        s.close()
