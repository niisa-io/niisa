# SPDX-License-Identifier: AGPL-3.0-only
"""The Explorer's Trash (the user, Dec 3): at the foot of the tree, how many models are in each
server's trash; its page lists them, restores one, deletes one for good or empties the trash."""

from __future__ import annotations

import json
import os
import socket
import subprocess

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_ui_4c import post


def models(binary, root):
    from test_links_4b5 import gearshop_doc, hr_doc
    for name, d in [("gearshop", gearshop_doc()), ("hr", hr_doc())]:
        (root / name / "data").mkdir(parents=True)
        (root / name / "model.json").write_text(json.dumps(d))
    for name in ("gearshop", "hr"):
        subprocess.run([str(binary), "compile", str(root / name)], check=True, capture_output=True)


class Served:
    """A server over a models folder: MCP on stdin, the Explorer's calls over HTTP."""

    def __init__(self, binary, root, *flags):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.token = "t" * 32
        self.proc = subprocess.Popen([str(binary), "serve", str(root), "--models", "--ui", str(self.port), *flags], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env={**os.environ, "NIISA_UI_TOKEN": self.token})
        self.mcp("describe_model", {"model": "HR"})  # up and serving

    def mcp(self, tool, args):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        self.proc.stdin.flush()
        return json.loads(json.loads(self.proc.stdout.readline())["result"]["content"][0]["text"])

    def ui(self, tool, **args):
        import time
        until = time.time() + 10
        while True:
            try:
                return post(f"http://127.0.0.1:{self.port}", {"tool": tool, "arguments": args}, self.token)[1]
            except OSError:
                assert time.time() < until
                time.sleep(0.05)

    def close(self):
        self.proc.stdin.close()
        self.proc.terminate()
        self.proc.wait(timeout=10)


@pytest.fixture
def served(binary, tmp_path):  # noqa: F811
    made = []

    def go(*flags, fresh=True):
        root = tmp_path / "models"
        if fresh:
            models(binary, root)
        made.append(Served(binary, root, *flags))
        return made[-1], root
    yield go
    for s in made:
        s.close()


def test_listed_restored_deleted_for_good_and_emptied(served):
    s, root = served()
    assert s.ui("server_info")["trash"] == 0
    assert s.ui("trash")["result"] == {"models": [], "kept_on_disk": True, "multi": True}
    assert s.mcp("create_model", {"name": "Scratch"})["model"] == "Scratch"
    # A model's Delete in the Explorer (its right-click menu) runs delete_model: to the trash.
    r = s.ui("delete_model", model="HR")  # Gearshop's link reads it
    assert not r["ok"] and "read by links" in r["result"]["problem"], r
    r = s.ui("delete_model", model="Gearshop")
    assert r["ok"] and r["result"]["trash"] == ["Gearshop"], r
    assert (root / ".trash" / "Gearshop" / "engine").is_dir()
    s.mcp("delete_model", {"model": "Scratch"})
    assert s.ui("server_info")["trash"] == 2
    t = s.ui("trash")["result"]["models"]
    assert [m["name"] for m in t] == ["Gearshop", "Scratch"]
    assert all(m["bytes"] > 0 and m["deleted"] > 1.7e9 for m in t), t

    # Restore: the model is served again, as it was.
    r = s.ui("trash_action", action="restore", model="Gearshop")
    assert r["ok"] and r["result"]["restored"] and "Gearshop" in r["result"]["models"], r
    assert (root / "gearshop").is_dir() or (root / "Gearshop").is_dir()
    assert "cubes" in s.mcp("describe_model", {"model": "Gearshop"})

    # Delete one for good: its folder is gone, and it cannot be restored.
    r = s.ui("trash_action", action="delete", model="Scratch")
    assert r["ok"] and r["result"] == {"deleted_for_good": ["Scratch"], "trash": []}, r
    assert not (root / ".trash" / "Scratch").exists()
    r = s.ui("trash_action", action="restore", model="Scratch")
    assert not r["ok"] and "no model" in r["result"]["problem"], r

    # Empty: every model in the trash, for good.
    s.mcp("delete_model", {"model": "Gearshop"})
    s.mcp("create_model", {"name": "Other"})
    s.mcp("delete_model", {"model": "Other"})
    r = s.ui("trash_action", action="empty")
    assert r["ok"] and sorted(r["result"]["deleted_for_good"]) == ["Gearshop", "Other"] and r["result"]["trash"] == [], r
    assert [p.name for p in (root / ".trash").iterdir()] == []
    assert s.ui("server_info")["trash"] == 0
    assert [m["name"] for m in s.ui("server_info")["models"]] == ["HR"]


def test_refusals(served):
    s, root = served()
    r = s.ui("trash_action", action="delete", model="Nope")
    assert not r["ok"] and "(the trash is empty)" in r["result"]["valid_options"], r
    s.mcp("delete_model", {"model": "Gearshop"})
    r = s.ui("trash_action", action="delete", model="../hr")  # only a name the trash lists
    assert not r["ok"] and r["result"]["valid_options"] == ["Gearshop"], r
    assert (root / "hr").is_dir()
    r = s.ui("trash_action", action="shred")
    assert not r["ok"] and r["result"]["valid_options"] == ["restore", "delete", "empty"], r
    assert (root / ".trash" / "Gearshop").is_dir()


def test_a_memory_only_server_keeps_its_trash_in_memory(served):
    s, _ = served("--memory-only")
    s.mcp("delete_model", {"model": "Gearshop"})
    t = s.ui("trash")["result"]
    assert t == {"models": [{"name": "Gearshop", "deleted": None, "bytes": None}], "kept_on_disk": False, "multi": True}, t
    r = s.ui("trash_action", action="delete", model="Gearshop")
    assert r["ok"] and r["result"]["trash"] == [], r
    assert s.ui("server_info")["trash"] == 0


def test_safe_mode_refuses(served, tmp_path):
    s, root = served()
    s.mcp("delete_model", {"model": "Gearshop"})
    s.close()
    s, _ = served("--safe", fresh=False)
    r = s.ui("trash_action", action="empty")
    assert not r["ok"], r
    assert (root / ".trash" / "Gearshop").is_dir()
