"""A Microsoft Agent Framework agent whose model and MCP tool calls both go through AI Gateway.

An OpenAIChatClient (Responses API) and MCPStreamableHTTPTool authenticate with refreshing Microsoft Entra
credentials. The caller needs Models User on the alias and Tools User on the MCP server.

Usage:
    cp .env.example .env      # then fill in the values
    python agent_framework_agent.py ["your question"]
"""

import asyncio
import os
import sys

from agent_framework import Agent, MCPStreamableHTTPTool
from agent_framework.openai import OpenAIChatClient
from dotenv import load_dotenv
from gateway_auth import async_token_provider, token_provider

INSTRUCTIONS = (
    "You answer questions about Microsoft technologies. Use the Microsoft Learn tools to find current "
    "documentation and cite the URLs you used. Keep answers under 120 words."
)
QUESTION = "What is Azure AI Gateway? Answer in three bullet points."


def settings() -> tuple[str, str, str]:
    load_dotenv()
    missing = [name for name in ("AI_GATEWAY_URL", "AI_GATEWAY_MODEL") if not os.environ.get(name)]
    if missing:
        sys.exit(f"Set {', '.join(missing)} in .env or your shell. See .env.example.")
    gateway_url = os.environ["AI_GATEWAY_URL"].rstrip("/")
    server = os.environ.get("AI_GATEWAY_MCP_SERVER", "learn")
    return gateway_url, os.environ["AI_GATEWAY_MODEL"], server


async def main() -> None:
    gateway_url, model, server = settings()
    question = " ".join(sys.argv[1:]) or QUESTION

    client = OpenAIChatClient(
        model=model,
        base_url=f"{gateway_url}/default/models/openai/v1/",
        api_key=async_token_provider,
    )

    mcp_tool = MCPStreamableHTTPTool(
        name="gateway-tools",
        url=f"{gateway_url}/default/toolservers/{server}/mcp",
        header_provider=lambda _: {"Authorization": f"Bearer {token_provider()}"},
        approval_mode="never_require",
        request_timeout=60,
    )

    async with mcp_tool:
        agent = Agent(client=client, name="docs-agent", instructions=INSTRUCTIONS, tools=mcp_tool)
        print(f"Model {model} and MCP server {server} through {gateway_url}\n")
        result = await agent.run(question)
        print(result.text)


if __name__ == "__main__":
    asyncio.run(main())
