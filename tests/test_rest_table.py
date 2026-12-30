# SPDX-License-Identifier: AGPL-3.0-only
"""The REST API's flat table for report tools (docs/rest-api.md, The table; the user Dec 29):
GET /v1/models/{model}/cubes/{cube}/table, read_slice from query parameters under the token's
rights, one record per cell or per row, JSON or CSV, a page of rows at a time with a next link."""

from __future__ import annotations

import csv
import http.client
import io
import json
from urllib.parse import quote

from test_http import Http, folder_with_tokens
from test_rest import rest
from test_rights import cli
from test_rust_engine import binary  # noqa: F401 (a fixture)

G0 = [f"P{i:02d}" for i in range(36, -1, -4)]  # the products under G0, in the hierarchy's order (the test model adds each first)


def get(s, path, token):
    c = http.client.HTTPConnection(s.host, s.port, timeout=30)
    c.request("GET", path, headers={"Authorization": f"Bearer {token}"})
    r = c.getresponse()
    body = r.read().decode()
    c.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, body


def test_the_table(binary, tmp_path):  # noqa: F811
    folder, tokens = folder_with_tokens(binary, tmp_path / "models")
    cli(binary, folder, "principal", "nobody-here", "--role", "outsiders")
    tokens["outsider"] = cli(binary, folder, "token", "create", "--principal", "nobody-here")["token"]
    s = Http(binary, folder)
    fc = tokens["fc"]
    try:
        cells = [{"cell": {"Product": p, "Month": m, "Measure": "Units"}, "value": str(10 * i + j + 1)}
                 for i, p in enumerate(G0[:3]) for j, m in enumerate(["Jan", "Feb"])]
        assert rest(s, "POST", "/v1/tools/write_cells", {"model": "A", "cube": "Sales", "cells": cells}, token=fc)[0] == 200
        base = "/v1/models/A/cubes/Sales/table"

        # long: one record per cell with a value, every dimension named
        status, _, body = get(s, f"{base}?rows=Product&rows.parent=G0&columns=Month&filter.Measure=Units", fc)
        t = json.loads(body)
        assert status == 200, body
        assert t["columns"] == ["Measure", "Product", "Month", "value"] and t["next"] is None
        assert len(t["data"]) == 6 and t["data"][0] == {"Measure": "Units", "Product": G0[0], "Month": "Jan", "value": "1.00"}
        assert sorted(float(r["value"]) for r in t["data"]) == [1, 2, 11, 12, 21, 22]

        # wide: one record per row; CSV with paging (limit 2 rows a page, include_empty for every product)
        q = f"{base}?rows=Product&rows.parent=G0&columns=Month&filter.Measure=Units&shape=wide&format=csv&include_empty=true&limit=4"
        seen, path, pages = [], q, 0
        while path:
            status, h, body = get(s, path, fc)
            assert status == 200 and h["content-type"].startswith("text/csv") and h["x-total-rows"] == "10", (status, h, body)
            page = list(csv.DictReader(io.StringIO(body)))
            assert list(page[0]) == ["Measure", "Product", "Jan", "Feb", "Mar"]
            seen += [r["Product"] for r in page]
            path = h.get("link", "")[1:].split(">")[0] if "link" in h else None
            pages += 1
        assert seen == G0 and pages == 3
        status, _, body = get(s, f"{base}?rows=Product&rows.parent=G0&columns=Month&filter.Measure=Units&shape=wide&limit=4&include_empty=true", fc)
        t = json.loads(body)
        assert t["total_rows"] == 10 and t["next"].endswith("offset=4") and "include_empty=true" in t["next"]
        assert t["data"][0]["Jan"] is not None and t["data"][3]["Jan"] is None

        # names that need quoting, in the path and the query
        status, _, body = get(s, f"/v1/models/{quote('A')}/cubes/{quote('Sales')}/table?rows=Month&filter.Product={quote('All Products')}&filter.Measure=Units", fc)
        assert status == 200 and {"Jan", "Feb"} <= {r["Month"] for r in json.loads(body)["data"]}, body

        # refusals keep niisa's error body
        status, _, body = get(s, f"{base}?rows=Prodcut", fc)
        assert status == 400 and "Prodcut" in json.loads(body)["problem"], body
        assert get(s, f"{base}?columns=Month", fc)[0] == 400
        assert get(s, f"{base}?rows=Product&format=xml", fc)[0] == 400
        assert get(s, f"{base}?rows=Product&nonsense=1", fc)[0] == 400
        assert get(s, "/v1/models/B/cubes/Sales/table?rows=Product", fc)[0] == 400  # a model the token cannot read is unknown
        assert get(s, "/v1/models/A/cubes/Sales/table?rows=Product", tokens["outsider"])[0] in (400, 403)
        assert rest(s, "POST", base + "?rows=Product", {}, token=fc)[0] == 405
        assert get(s, base + "?rows=Product", "niisa_pat_" + "0" * 64)[0] == 401
        # the description lists the table
        assert "/v1/models/{model}/cubes/{cube}/table" in rest(s, "GET", "/v1/openapi.json", token=fc)[1]["paths"]
    finally:
        s.close()
