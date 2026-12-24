# SPDX-License-Identifier: Apache-2.0
"""niisa with the OpenAI Agents SDK: an agent that answers from the sample model.

    pip install openai-agents          # Python 3.10 or later
    niisa init                         # the models folder, with the sample model Hockey Stick
    OPENAI_API_KEY=... python openai_agents.py "What was Group revenue in FY26, Actual, in AUD?"

NIISA (the niisa binary) and NIISA_MODELS (the models folder) can be set; MODEL names the model
(default gpt-5-mini). Over HTTP instead (a server started with --http, docs/integrations.md):
NIISA_URL=http://127.0.0.1:8770/mcp and NIISA_TOKEN_FILE=PATH (a token from niisa token create)."""
import asyncio
import os
import sys
from pathlib import Path

from agents import Agent, Runner
from agents.mcp import MCPServerStdio, MCPServerStreamableHttp

NIISA = os.environ.get("NIISA", "niisa")
FOLDER = os.environ.get("NIISA_MODELS", str(Path.home() / ".local/niisa/models"))
URL = os.environ.get("NIISA_URL")


def niisa_server():
    if URL:
        # Over HTTP: the token is read from a file, never written in the script or a command line.
        token = Path(os.environ["NIISA_TOKEN_FILE"]).read_text().strip()
        return MCPServerStreamableHttp(
            name="niisa",
            params={"url": URL, "headers": {"Authorization": f"Bearer {token}"}},
            client_session_timeout_seconds=60,
        )
    # The same command `niisa mcp-config json` writes: one shared server for the folder.
    return MCPServerStdio(
        name="niisa",
        params={"command": NIISA, "args": ["connect", "--start", FOLDER]},
        client_session_timeout_seconds=60,
    )


async def main(question: str) -> str:
    async with niisa_server() as niisa:
        agent = Agent(
            name="Planner",
            instructions=(
                "You answer planning questions from niisa. Call describe_model first, keep reads "
                "bounded, and plan changes in a sandbox. Give numbers exactly as niisa returns them."
            ),
            model=os.environ.get("MODEL", "gpt-5-mini"),
            mcp_servers=[niisa],
        )
        result = await Runner.run(agent, question, max_turns=15)
        return result.final_output


if __name__ == "__main__":
    print(asyncio.run(main(" ".join(sys.argv[1:]) or "What was Group revenue in FY26, Actual, in AUD?")))
