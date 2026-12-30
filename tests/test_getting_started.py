# SPDX-License-Identifier: AGPL-3.0-only
"""Getting started (Release 1): niisa init sets up a models folder with the sample model,
niisa mcp-config writes an MCP client's configuration, and niisa connect --start starts the
folder's server once however many sessions ask at the same moment. HOME is a temporary folder,
so no real client configuration is touched; paths stay relative, as a Unix socket's must be short."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from test_rust_engine import binary  # noqa: F401 (a fixture)

FX_READ = {"model": "Hockey Stick", "cube": "FX",
           "cells": [{"Currency": "GBP", "Time": "Jul-26", "Version": "Budget", "FX Measure": "Average Rate"}]}


_HOMES = {}


def home(tmp_path):
    """A short home folder for the test: the models folder's socket must fit in 104 bytes, and
    pytest's temporary folders on macOS are longer than that with .local/niisa/models added."""
    import tempfile
    if tmp_path not in _HOMES:
        _HOMES[tmp_path] = Path(tempfile.mkdtemp(prefix="nh-", dir="/tmp" if os.path.isdir("/tmp") else None))
    return _HOMES[tmp_path]


def run(binary, tmp_path, *args, env=None):  # noqa: F811
    e = {k: v for k, v in os.environ.items() if k != "NIISA_MODELS"}
    e.update({"HOME": str(home(tmp_path)), **(env or {})})
    out = subprocess.run([str(binary), *args], cwd=tmp_path, env=e, capture_output=True, text=True, timeout=120)
    return out.returncode, out.stdout, out.stderr


def test_init_sets_up_the_default_folder_and_keeps_it(binary, tmp_path):  # noqa: F811
    code, out, err = run(binary, tmp_path, "init")
    assert code == 0, err
    r = json.loads(out)
    folder = home(tmp_path) / ".local" / "niisa" / "models"
    assert r["folder"] == str(folder) and r["sample"]["created"] and r["models"] == ["Hockey Stick"]
    assert (folder / "Hockey Stick" / "engine" / "api.json").exists()
    (folder / "Hockey Stick" / "model.json").write_text((folder / "Hockey Stick" / "model.json").read_text() + "\n")
    _, out, _ = run(binary, tmp_path, "init")
    assert json.loads(out)["sample"]["kept"] is True
    # niisa init DIR keeps its meaning: one empty model.
    code, out, err = run(binary, tmp_path, "init", "empty")
    assert code == 0 and (tmp_path / "empty" / "engine").is_dir(), err


def test_mcp_config_merges_into_claude_desktop_and_keeps_a_backup(binary, tmp_path):  # noqa: F811
    run(binary, tmp_path, "init")
    import sys
    rel = "Library/Application Support/Claude" if sys.platform == "darwin" else ".config/Claude"
    conf = home(tmp_path) / rel / "claude_desktop_config.json"
    conf.parent.mkdir(parents=True)
    conf.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    code, out, err = run(binary, tmp_path, "mcp-config", "claude-desktop")
    assert code == 0, err
    r = json.loads(out)
    doc = json.loads(conf.read_text())
    assert doc["theme"] == "dark" and doc["mcpServers"]["other"] == {"command": "x"}
    entry = doc["mcpServers"]["niisa"]
    assert entry["args"] == ["connect", "--start", str(home(tmp_path) / ".local" / "niisa" / "models")]
    assert os.path.isabs(entry["command"]) and r["backup"].endswith(".bak")
    assert json.loads(open(r["backup"]).read())["mcpServers"] == {"other": {"command": "x"}}
    assert json.loads(run(binary, tmp_path, "mcp-config", "claude-desktop")[1])["unchanged"] is True
    # A file that is not JSON is left alone.
    conf.write_text("{ not json")
    code, _, err = run(binary, tmp_path, "mcp-config", "claude-desktop")
    assert code == 1 and "not valid JSON" in err and conf.read_text() == "{ not json"


def test_mcp_config_prints_for_claude_code_and_json(binary, tmp_path):  # noqa: F811
    models = home(tmp_path) / "models"
    code, out, _ = run(binary, tmp_path, "mcp-config", "claude-code", str(models))
    r = json.loads(out)
    assert code == 0 and r["run"].startswith("claude mcp add --scope user niisa -- ")
    assert r["run"].endswith(f"connect --start {models}") and "warning" in r  # no such folder yet
    _, out, _ = run(binary, tmp_path, "mcp-config", "json", str(models), "--command", "niisa")
    assert json.loads(out)["mcpServers"]["niisa"] == {"command": "niisa", "args": ["connect", "--start", str(models)]}
    code, _, err = run(binary, tmp_path, "mcp-config", "vscode")
    assert code == 1 and "unknown client" in err


def test_connect_start_starts_one_server_for_sessions_at_once(binary, tmp_path):  # noqa: F811
    env = {"NIISA_MODELS": "models"}
    assert run(binary, tmp_path, "init", env=env)[0] == 0
    lines = "\n".join(json.dumps(m) for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_cells", "arguments": FX_READ}},
    ]) + "\n"

    def session(_):
        out = subprocess.run([str(binary), "connect", "--start", "models", "--memory-only"], cwd=tmp_path, input=lines,
                             env={**os.environ, "HOME": str(home(tmp_path))}, capture_output=True, text=True, timeout=120)
        return out.stdout

    try:
        with ThreadPoolExecutor(4) as pool:
            answers = list(pool.map(session, range(4)))
        for a in answers:
            replies = [json.loads(line) for line in a.splitlines()]  # nothing but MCP on stdout
            cells = json.loads(replies[-1]["result"]["content"][0]["text"])["cells"]
            assert cells[0]["value"] == "1.865962"
        log = (tmp_path / "models" / "logs" / "server.out").read_text()
        assert log.count('"ready"') == 1 and "in use by another" not in log
    finally:
        subprocess.run([str(binary), "stop", "models"], cwd=tmp_path, capture_output=True, timeout=60)


def test_a_folder_too_long_for_the_socket_is_refused_at_once(binary, tmp_path):  # noqa: F811
    # macOS allows 104 bytes for a socket's path: mcp-config refuses a folder past it, and
    # connect --start says why at once instead of waiting for a server that cannot listen.
    import time
    folder = tmp_path / ("x" * 60) / ("y" * 60) / "models"
    code, out, err = run(binary, tmp_path, "mcp-config", "json", str(folder))
    assert code != 0 and "too long" in err, (out, err)
    run(binary, tmp_path, "init", env={"NIISA_MODELS": str(folder)})
    t = time.time()
    out = subprocess.run([str(binary), "connect", "--start", str(folder)], input="", capture_output=True, text=True, timeout=60)
    assert out.returncode != 0 and "too long" in out.stderr and time.time() - t < 10, out.stderr


def test_connect_start_with_no_folder_sets_up_the_default_on_first_use(binary, tmp_path):  # noqa: F811
    # What an MCP registry entry runs: `uvx niisa connect --start`, with no folder and no init
    # first. Three sessions at once: the sample is set up once, one server serves them all.
    lines = "\n".join(json.dumps(m) for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_cells", "arguments": FX_READ}},
    ]) + "\n"
    h = home(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "NIISA_MODELS"}
    env["HOME"] = str(h)
    models = h / ".local" / "niisa" / "models"

    def session(_):
        out = subprocess.run([str(binary), "connect", "--start", "--memory-only"], cwd=tmp_path, input=lines,
                             env=env, capture_output=True, text=True, timeout=180)
        return out.stdout, out.stderr

    try:
        with ThreadPoolExecutor(3) as pool:
            answers = list(pool.map(session, range(3)))
        for out, err in answers:
            replies = [json.loads(line) for line in out.splitlines()]  # nothing but MCP on stdout
            cells = json.loads(replies[-1]["result"]["content"][0]["text"])["cells"]
            assert cells[0]["value"] == "1.865962", err
        assert (models / "Hockey Stick" / "engine").is_dir()
        assert not [p for p in models.parent.iterdir() if p.name.startswith(".niisa-init")]
        log = (models / "logs" / "server.out").read_text()
        assert log.count('"ready"') == 1
    finally:
        subprocess.run([str(binary), "stop", str(models)], env=env, capture_output=True, timeout=60)


def test_no_command_from_a_pipe_serves_the_default_folder(binary, tmp_path):  # noqa: F811
    # What a directory that builds the command from the PyPI name alone runs: `uvx niisa`, no
    # command, started by an MCP client (input a pipe). It serves as `niisa connect --start` does.
    lines = "\n".join(json.dumps(m) for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_cells", "arguments": FX_READ}},
    ]) + "\n"
    h = home(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "NIISA_MODELS"}
    env["HOME"] = str(h)
    models = h / ".local" / "niisa" / "models"
    try:
        out = subprocess.run([str(binary)], cwd=tmp_path, input=lines, env=env, capture_output=True, text=True, timeout=180)
        replies = [json.loads(line) for line in out.stdout.splitlines()]  # nothing but MCP on stdout
        cells = json.loads(replies[-1]["result"]["content"][0]["text"])["cells"]
        assert cells[0]["value"] == "1.865962", out.stderr
        assert "connect --start" in out.stderr
    finally:
        subprocess.run([str(binary), "stop", str(models)], env=env, capture_output=True, timeout=60)


def test_no_command_otherwise_prints_the_usage(binary, tmp_path):  # noqa: F811
    # Input from /dev/null or a file (a script, a CI step): the usage text and status 2, as before.
    out = subprocess.run([str(binary)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert out.returncode == 2 and "Usage:" in out.stderr and not out.stdout
    f = tmp_path / "in.txt"
    f.write_text("")
    with open(f) as inp:
        out = subprocess.run([str(binary)], stdin=inp, capture_output=True, text=True, timeout=30)
    assert out.returncode == 2 and "Usage:" in out.stderr
