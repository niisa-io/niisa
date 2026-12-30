# SPDX-License-Identifier: AGPL-3.0-only
"""A ready-to-file issue (0.2 item 10; the user, Dec 29: the model's shape plus the names the call
used, by default; report_issue for any reader, saved in reports/; log lines for server admins only;
it sends nothing): report_issue and niisa report."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from test_rights import SALES, cli, model_folder
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_tokens import Socket, call


def test_report_issue(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    s = Socket(binary, folder)
    try:
        pat = s.session("--principal", "pat")
        bad, err = call(pat, "read_cells", model="A", cube="Sales", cells=[{**SALES, "Month": "Jnu"}])
        assert err
        r, err = call(pat, "report_issue", model="A", summary="read_cells refused a month I expected to exist.")
        assert not err, r
        body = r["body"]
        assert r["title"].startswith("read_cells: read_cells refused")
        assert "## The call" in body and "Jnu" in body and bad["problem"][:30] in body
        assert "**Product**: 45 elements, 40 leaves, 3 levels" in body and "**Sales**: Product × Month × Measure" in body
        assert "P17" not in body  # an element the call did not name
        assert r["contains"]["element_names"] == "only those the call named" and r["contains"]["cell_values"] is False
        assert "Nothing was sent" in r["note"]
        saved = Path(r["file"])
        assert saved.parent == folder / "reports" and saved.read_text().startswith("# read_cells:")
        assert stat.S_IMODE(os.stat(saved).st_mode) == 0o600
        # every element, and the cells the call touched, when asked
        w = {"tool": "write_cells", "arguments": {"cube": "Sales", "cells": [{"cell": SALES, "value": "3"}]}, "answer": {"note": "made up"}}
        assert not call(pat, "write_cells", model="A", cube="Sales", cells=[{"cell": SALES, "value": "3"}])[1]
        r, err = call(pat, "report_issue", model="A", summary="Writes look wrong.", call=w, include_elements=True, include_values=True)
        assert not err and "P17" in r["body"] and "## The cells it touched" in r["body"] and "3.00" in r["body"], r["body"][:2000]
        assert r["contains"] == {"element_names": "every element", "rules": True, "cell_values": True, "log_events": r["contains"]["log_events"]}
        # no call: says so; a summary is needed
        r, err = call(pat, "report_issue", model="A", summary="Just slow.", last_error=False)
        assert not err and "No call is named." in r["body"]
        r, err = call(pat, "report_issue", model="A", summary=" ")
        assert err and "summary" in r["problem"]
    finally:
        s.close()


def test_only_server_admins_get_log_lines(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "fc", "--role", "forecasters")
    cli(binary, folder, "grant", "forecasters", "A", "read")
    logs = tmp_path / "logs"
    short = Path(tempfile.mkdtemp(prefix="niisa"))  # a socket's path has at most 104 bytes on macOS
    sock = short / "s.sock"
    proc = subprocess.Popen([str(binary), "serve", str(folder), "--models", "--memory-only", "--socket", str(sock), "--log-dir", str(logs)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    s = Socket.__new__(Socket)
    s.exe, s.dir, s.sock, s.proc, s.clients = binary, tmp_path, sock, proc, []
    until = time.time() + 30
    while not sock.exists():
        assert time.time() < until
        time.sleep(0.05)
    try:
        boss, fc = s.session("--principal", "boss"), s.session("--principal", "fc")
        call(fc, "read_slice", model="A", cube="Sales", rows={"dimension": "Nope"})
        r, err = call(fc, "report_issue", model="A", summary="x")
        assert not err and r["contains"]["log_events"] == 0 and "latest warnings" not in r["body"]
        assert call(fc, "report_issue", model="B", summary="x")[0]["error"]  # a model it cannot read
        r, err = call(boss, "report_issue", model="A", summary="x", last_error=False)
        assert not err and isinstance(r["contains"]["log_events"], int)
    finally:
        for c in s.clients:
            c.kill()
        proc.kill()
        proc.wait()
        shutil.rmtree(short, ignore_errors=True)


def test_the_command(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, Path(tempfile.mkdtemp(prefix="niisa")) / "m")  # short: the socket goes in it
    proc = subprocess.Popen([str(binary), "serve", str(folder), "--models", "--memory-only", "--socket", str(folder / "niisa.sock")],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        until = time.time() + 60
        while not (folder / "niisa.sock").exists():
            assert time.time() < until
            time.sleep(0.05)
        (tmp_path / "call.json").write_text('{"tool": "read_cells", "arguments": {"cube": "Sales", "cells": [{"Month": "Jnu"}]}, "answer": {"error": "ApiError"}}')
        out = subprocess.run([str(binary), "report", "A", "--summary", "A month went missing.", "--call", str(tmp_path / "call.json"),
                              "--models", str(folder)], capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        assert out.stdout.startswith("# read_cells: A month went missing.") and "Jnu" in out.stdout and "Nothing was sent" in out.stdout
        assert len(list((folder / "reports").glob("*.md"))) == 1
    finally:
        proc.kill()
        proc.wait()
    gone = subprocess.run([str(binary), "report", "A", "--summary", "x", "--models", str(folder)], capture_output=True, text=True, timeout=60)
    assert gone.returncode != 0 and "start it" in gone.stderr
