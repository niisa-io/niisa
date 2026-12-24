# SPDX-License-Identifier: AGPL-3.0-only
"""engine/src/tools.json and docs/tools.md match the reference's MCP tool definitions
(scripts/tools_doc.py), and the docs index and AGENTS.md name every tool, so none can fall behind
the server."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = [t["name"] for t in json.loads((ROOT / "engine" / "src" / "tools.json").read_text())["tools"]]


def test_tool_reference_is_current():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "tools_doc.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout


def test_every_tool_is_listed_in_agents_md_and_the_index():
    agents = (ROOT / "AGENTS.md").read_text()
    index = (ROOT / "docs" / "README.md").read_text()
    for name in TOOLS:
        assert f"| `{name}` |" in agents, f"AGENTS.md's tool table lacks {name}"
        assert f"`{name}`" in index, f"docs/README.md does not mention {name}"
