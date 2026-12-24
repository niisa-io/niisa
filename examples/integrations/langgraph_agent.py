# SPDX-License-Identifier: Apache-2.0
"""niisa with LangGraph: an agent over niisa's MCP tools (LangChain's create_agent builds a LangGraph graph).

    pip install langchain langchain-mcp-adapters langchain-openai     # Python 3.10 or later
    niisa init
    OPENAI_API_KEY=... python langgraph_agent.py "What was Group revenue in FY26, Actual, in AUD?"

NIISA, NIISA_MODELS, MODEL, NIISA_URL and NIISA_TOKEN_FILE as in openai_agents.py (MODEL default
openai:gpt-5-mini)."""
import asyncio
import os
import sys
from pathlib import Path

from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain.agents import create_agent

NIISA = os.environ.get("NIISA", "niisa")
FOLDER = os.environ.get("NIISA_MODELS", str(Path.home() / ".local/niisa/models"))
URL = os.environ.get("NIISA_URL")


def niisa_connection():
    if URL:
        # Over HTTP: the token is read from a file, never written in the script or a command line.
        token = Path(os.environ["NIISA_TOKEN_FILE"]).read_text().strip()
        return {"transport": "streamable_http", "url": URL, "headers": {"Authorization": f"Bearer {token}"}}
    return {"command": NIISA, "args": ["connect", "--start", FOLDER], "transport": "stdio"}


async def main(question: str) -> str:
    client = MultiServerMCPClient({"niisa": niisa_connection()})
    tools = await client.get_tools()
    agent = create_agent(
        os.environ.get("MODEL", "openai:gpt-5-mini"),
        tools,
        system_prompt=(
            "You answer planning questions from niisa. Call describe_model first, keep reads "
            "bounded, and plan changes in a sandbox. Give numbers exactly as niisa returns them."
        ),
    )
    result = await agent.ainvoke({"messages": [{"role": "user", "content": question}]}, {"recursion_limit": 30})
    return result["messages"][-1].content


if __name__ == "__main__":
    print(asyncio.run(main(" ".join(sys.argv[1:]) or "What was Group revenue in FY26, Actual, in AUD?")))
