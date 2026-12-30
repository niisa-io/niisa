# SPDX-FileCopyrightText: 2026 The niisa authors
# SPDX-License-Identifier: Apache-2.0
"""A small client for niisa's REST API (docs/rest-api.md), for scripts and data pipelines that
do not speak MCP. One file, Python's standard library only: copy it into your project.

    from niisa_client import Client
    niisa = Client("http://127.0.0.1:8770", token="niisa_pat_...")
    niisa.call("describe_model", model="Sales")
    niisa.write("Sales", "Sales", [{"cell": {"Product": "P1", "Month": "Jan"}, "value": "12"}])
    grid = niisa.read_slice("Sales", "Sales", rows={"dimension": "Product"}, columns={"dimension": "Month"})
    rows = niisa.table("Sales", "Sales", rows="Product", columns="Month", filter={"Version": "Budget"})

Every tool is `call(tool, **arguments)`; its answer comes back as a dict. A refusal raises
NiisaError with niisa's problem, valid_options and suggestion. The helpers below are a few lines
each over `call`.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Iterable

__all__ = ["Client", "NiisaError"]


class NiisaError(Exception):
    """niisa refused a call (nothing changed), or the server could not be reached."""

    def __init__(self, status: int, body: dict):
        self.status, self.body = status, body
        self.error = body.get("error", "")
        self.problem = body.get("problem") or body.get("error") or ""
        self.valid_options = body.get("valid_options", [])
        self.suggestion = body.get("suggestion", "")
        super().__init__(f"{status} {self.error}: {self.problem}" + (f" ({self.suggestion})" if self.suggestion else ""))


class Client:
    """niisa's REST API at `url` (the server's --http address; a URL ending in /mcp is taken too),
    with a token from `niisa token create`."""

    def __init__(self, url: str, token: str, timeout: float = 600, retries: int = 3):
        url = url.rstrip("/")
        if url.endswith("/mcp"):
            url = url[: -len("/mcp")]
        self.url, self.token, self.timeout, self.retries = url, token, timeout, retries

    # ----- the API ---------------------------------------------------------------------------
    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                text = e.read()
                try:
                    answer = json.loads(text) if text else {}
                except ValueError:
                    answer = {"error": text.decode(errors="replace")}
                if e.code in (429, 503) and attempt < self.retries:
                    # too many requests, or a model still opening: wait as told, then again
                    time.sleep(float(e.headers.get("Retry-After") or 1) * (attempt + 1))
                    continue
                raise NiisaError(e.code, answer if isinstance(answer, dict) else {"error": str(answer)}) from None
            except urllib.error.URLError as e:
                raise NiisaError(0, {"error": "Unreachable", "problem": f"{self.url}: {e.reason}"}) from None
        raise AssertionError("not reached")

    def call(self, tool: str, **arguments: Any) -> dict:
        """Any niisa tool, by name, with its arguments; its answer. Give op_id to writes you may
        retry: niisa applies one op_id once."""
        return self._request("POST", f"/v1/tools/{tool}", arguments)

    def table(self, model: str, cube: str, rows: str, columns: str | None = None, filter: dict | None = None,
              shape: str = "long", **params: Any) -> list[dict]:
        """A cube's cells as flat records (GET /v1/models/{model}/cubes/{cube}/table), every page:
        one per cell (shape="long": each dimension's element and value) or per row (shape="wide").
        params: rows_parent, rows_leaves, columns_parent, sandbox, include_empty, formatted, locale."""
        from urllib.parse import quote, urlencode
        q: dict[str, Any] = {"rows": rows, "shape": shape}
        if columns:
            q["columns"] = columns
        for k, v in (filter or {}).items():
            q[f"filter.{k}"] = v
        for k, v in params.items():
            q[k.replace("rows_", "rows.", 1).replace("columns_", "columns.", 1)] = str(v).lower() if isinstance(v, bool) else v
        path: str | None = f"/v1/models/{quote(model, safe='')}/cubes/{quote(cube, safe='')}/table?{urlencode(q)}"
        records: list[dict] = []
        while path:
            page = self._request("GET", path)
            records += page["data"]
            path = page.get("next")
        return records

    def openapi(self) -> dict:
        """The OpenAPI 3.1 description of the tools this token may call."""
        return self._request("GET", "/v1/openapi.json")

    def tools(self) -> list[str]:
        """The tools this token may call."""
        return sorted(p.rsplit("/", 1)[-1] for p in self.openapi()["paths"])

    # ----- helpers -------------------------------------------------------------------------------
    def models(self) -> list[str]:
        """The models this token may read."""
        return [m["name"] for m in self.call("describe_model").get("models", [])]

    def read_cells(self, model: str, cube: str, cells: list[dict]) -> list:
        """Values of cells given as {dimension: element}, in order."""
        return [c.get("value") for c in self.call("read_cells", model=model, cube=cube, cells=cells)["cells"]]

    def read_slice(self, model: str, cube: str, **arguments: Any) -> dict:
        """read_slice: rows, columns, a filter and so on, as the tool takes them."""
        return self.call("read_slice", model=model, cube=cube, **arguments)

    def write(self, model: str, cube: str, cells: Iterable[dict], name: str = "rest-client", op_id: str | None = None,
              keep_mine: bool = False, chunk: int = 1000) -> dict:
        """Write cells ({"cell": {dimension: element}, "value": ...}) in a sandbox of their own and
        commit it: all of them become one new version, or none (the sandbox is discarded on any
        refusal, and the refusal raised). Returns commit_sandbox's answer."""
        sandbox = self.call("create_sandbox", model=model, name=name)["sandbox"]
        try:
            batch: list[dict] = []
            n = 0
            for c in cells:
                batch.append(c)
                if len(batch) == chunk:
                    self._write(model, cube, sandbox, batch, op_id, n)
                    batch, n = [], n + 1
            if batch:
                self._write(model, cube, sandbox, batch, op_id, n)
            return self.call("commit_sandbox", model=model, sandbox=sandbox, **({"keep_mine": True} if keep_mine else {}))
        except BaseException:
            try:
                self.call("discard_sandbox", model=model, sandbox=sandbox)
            except NiisaError:
                pass
            raise

    def _write(self, model, cube, sandbox, batch, op_id, n):
        extra = {"op_id": f"{op_id}-{n}"} if op_id else {}
        self.call("write_cells", model=model, cube=cube, sandbox=sandbox, cells=batch, **extra)

    def load(self, model: str, **arguments: Any) -> dict:
        """load_data: a CSV or Parquet file from the model's import folder into one or more cubes
        (dry_run=True first to see what it would do)."""
        return self.call("load_data", model=model, **arguments)

    def load_dimension(self, model: str, dimension: str, rows: list[dict], **arguments: Any) -> dict:
        """load_dimension from rows: element, parent, weight, type and attribute columns."""
        return self.call("load_dimension", model=model, dimension=dimension, rows=rows, **arguments)
