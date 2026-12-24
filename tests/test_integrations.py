# SPDX-License-Identifier: AGPL-3.0-only
"""The integration recipes (docs/integrations.md), run as tests.

The live tests start a real agent, so they cost money and run only when asked:
NIISA_LIVE_AGENTS=1. The Claude Code test needs `claude` signed in; the OpenAI Agents SDK and
LangGraph tests need OPENAI_API_KEY (a key with a spend limit, never a work key) and their
packages (Python 3.10 or later). Each asks the same question of the sample model and checks the
answer: Group revenue, FY26, Actual, in AUD = 13,157,095.27."""
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)

ROOT = Path(__file__).resolve().parent.parent
RECIPES = ROOT / "examples" / "integrations"
# Asked as a person would: "in AUD" once led an agent to Currency = AUD, the Australian entity
# alone (Dec 11); the sample's measures were renamed so it reads Reporting Currency (AUD).
QUESTION = ("In the niisa model 'Hockey Stick', what was Group revenue for FY26, version Actual, in AUD? "
            "Answer with the number.")
LIVE = pytest.mark.skipif(os.environ.get("NIISA_LIVE_AGENTS") != "1",
                          reason="starts a real agent (costs money): set NIISA_LIVE_AGENTS=1")


def answered(text):
    return re.search(r"13[,\s]?157[,\s]?095", text or "") is not None


@pytest.fixture
def folder(binary):  # noqa: F811
    """A models folder with the sample model, made as the README says; its server stopped after.
    Under /tmp: pytest's own temporary folders are too long a path for the server's socket."""
    import tempfile
    short = tempfile.mkdtemp(prefix="niisa-", dir="/tmp" if os.path.isdir("/tmp") else None)
    f = Path(short) / "models"
    env = {**os.environ, "NIISA_MODELS": str(f)}
    out = subprocess.run([str(binary), "init"], env=env, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    yield f
    subprocess.run([str(binary), "stop", str(f)], capture_output=True, timeout=60)
    shutil.rmtree(short, ignore_errors=True)


def mcp_entry(binary, folder):  # noqa: F811
    out = subprocess.run([str(binary), "mcp-config", "json", str(folder)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)["mcpServers"]


def agent_env():
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)  # sign-in only: an API key in the environment is never used
    return env


def test_recipes_compile_and_use_the_command_mcp_config_writes(binary, folder):  # noqa: F811
    entry = mcp_entry(binary, folder)["niisa"]
    assert entry["args"][:2] == ["connect", "--start"]
    doc = (ROOT / "docs" / "integrations.md").read_text()
    for recipe in sorted(RECIPES.glob("*.py")):
        py_compile.compile(str(recipe), doraise=True)
        assert '"connect", "--start"' in recipe.read_text(), recipe.name
        assert f"examples/integrations/{recipe.name}" in doc, f"{recipe.name} is not in docs/integrations.md"
        # over HTTP: the address and a token file from the environment, the token never in the script
        # (the plain client shows the stdio transport only)
        text = recipe.read_text()
        if recipe.name != "plain_client.py":
            assert 'os.environ.get("NIISA_URL")' in text and 'os.environ["NIISA_TOKEN_FILE"]' in text, recipe.name
        assert "niisa_pat_" not in text, recipe.name
    assert "## Over HTTP" in doc and "Authorization: Bearer" in doc


def test_the_plain_client_lists_tools_and_calls_one(binary, folder):  # noqa: F811
    """The standard-library client needs no agent and no key: it lists the tools and calls one."""
    env = {**os.environ, "NIISA": str(binary), "NIISA_MODELS": str(folder)}
    script = str(RECIPES / "plain_client.py")
    tools = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True, timeout=120)
    assert tools.returncode == 0, tools.stderr
    assert {"describe_model", "read_cells", "commit_sandbox"} <= set(tools.stdout.split())
    out = subprocess.run([sys.executable, script, "describe_model", '{"model": "Hockey Stick"}'], env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert "PnL" in out.stdout
    bad = subprocess.run([sys.executable, script, "describe_model", '{"model": "No Such Model"}'], env=env,
                         capture_output=True, text=True, timeout=120)
    assert bad.returncode != 0
    missing = subprocess.run([sys.executable, script], env={**env, "NIISA": str(folder / "no-such-niisa")},
                             capture_output=True, text=True, timeout=120)
    assert missing.returncode != 0 and "was not found" in missing.stderr and "Traceback" not in missing.stderr


@LIVE
@pytest.mark.skipif(shutil.which("claude") is None, reason="needs Claude Code (`claude`)")
def test_claude_code_answers_from_the_sample_model(binary, folder, tmp_path):  # noqa: F811
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": mcp_entry(binary, folder)}))
    out = subprocess.run(
        ["claude", "-p", QUESTION, "--mcp-config", str(config), "--strict-mcp-config",
         "--allowedTools", "mcp__niisa", "--disallowedTools", "Bash", "Write", "Edit", "WebFetch", "WebSearch", "Agent",
         "--model", os.environ.get("NIISA_LIVE_CLAUDE_MODEL", "haiku"), "--max-turns", "15", "--output-format", "json"],
        cwd=tmp_path, env=agent_env(), capture_output=True, text=True, timeout=600)
    assert out.returncode == 0, out.stderr[-2000:]
    result = json.loads(out.stdout)
    assert answered(result.get("result")), result.get("result")


def run_recipe(binary, folder, name):  # noqa: F811
    if not os.environ.get("OPENAI_API_KEY"):
        pytest.skip("needs OPENAI_API_KEY (a key with a spend limit)")
    if sys.version_info < (3, 10):
        pytest.skip("the SDK needs Python 3.10 or later")
    env = {**agent_env(), "NIISA": str(binary), "NIISA_MODELS": str(folder)}
    out = subprocess.run([sys.executable, str(RECIPES / name), QUESTION], env=env, capture_output=True, text=True, timeout=600)
    if "ModuleNotFoundError" in out.stderr:
        pytest.skip(out.stderr.strip().splitlines()[-1])
    assert out.returncode == 0, out.stderr[-2000:]
    assert answered(out.stdout), out.stdout


@LIVE
def test_openai_agents_sdk_answers_from_the_sample_model(binary, folder):  # noqa: F811
    run_recipe(binary, folder, "openai_agents.py")


@LIVE
def test_langgraph_answers_from_the_sample_model(binary, folder):  # noqa: F811
    run_recipe(binary, folder, "langgraph_agent.py")
