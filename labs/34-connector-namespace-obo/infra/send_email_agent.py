"""A LangChain agent that sends email as the signed-in user through Azure AI Gateway.

The agent signs in with your Azure CLI account and sends the same Microsoft Entra ID token to the gateway's model
endpoint and to its outlook-mail MCP server. For each tool call, the gateway exchanges that token on-behalf-of you
for an Azure API Connections token, and the Connector Namespace's per-user Office 365 Outlook server sends the mail
from your own mailbox. The agent holds no API key, no client secret, and no Outlook credential.

The first time you use the server, Outlook needs your consent. The tool call then fails with the JSON-RPC error
-32001 and a consent link: the script prints the link, waits while you sign in and allow access, then continues.

Usage:
    az login                    # as a user of the tenant that the access policies allow
    cp .env.example .env        # then fill in the values
    python send_email_agent.py ["your request"]
"""

import asyncio
import base64
import json
import os
import sys

import httpx
from azure.identity import AzureCliCredential, get_bearer_token_provider
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.interceptors import MCPToolCallRequest
from langchain_openai import ChatOpenAI
from mcp.types import CallToolResult, TextContent

# A delegated (user) token for Azure AI Gateway: the gateway exchanges it on-behalf-of the user.
AI_GATEWAY_SCOPE = "https://ai.gateway.azure.com/.default"
CONSENT_REQUIRED = -32001
SERVER = "outlook"
# The read-only tool that checks consent: the lab's tool name, or the default name when the portal creates the connector.
READ_TOOLS = ("list_my_emails", "GetEmailsV3")
REQUEST = (
    "Send me an email with the subject 'Hello from Azure AI Gateway'. In two short sentences, say that a LangChain "
    "agent sent it from my own mailbox through Azure AI Gateway, on my behalf."
)


class GatewayAuth(httpx.Auth):
    """Sends a fresh bearer token on every MCP request. The token provider caches and refreshes it."""

    def __init__(self, token_provider):
        self.token_provider = token_provider

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token_provider()}"
        yield request


async def report_empty_success(request: MCPToolCallRequest, handler) -> CallToolResult:
    """Outlook's send_email returns no content when it succeeds. Given an empty result, the model may decide the call
    failed and send the email again, so this interceptor tells it that the call succeeded."""
    result = await handler(request)
    if isinstance(result, CallToolResult) and not result.isError and not result.content:
        return result.model_copy(update={"content": [TextContent(type="text", text="Succeeded.")]})
    return result


def settings() -> tuple[str, str, str]:
    load_dotenv()
    missing = [name for name in ("AI_GATEWAY_URL", "AI_GATEWAY_MODEL") if not os.environ.get(name)]
    if missing:
        sys.exit(f"Set {', '.join(missing)} in .env or your shell. See .env.example.")
    gateway_url = os.environ["AI_GATEWAY_URL"].rstrip("/")
    server = os.environ.get("AI_GATEWAY_MCP_SERVER", "outlook-mail")
    return gateway_url, os.environ["AI_GATEWAY_MODEL"], server


def signed_in_user(token: str) -> str:
    """Reads the user's sign-in name from the token's claims. The script only displays it; the gateway validates it."""
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    user = claims.get("upn") or claims.get("preferred_username")
    if not user:
        sys.exit("Sign in to the Azure CLI as a user (az login). The on-behalf-of flow needs a user, not an app.")
    return user


def consent_url(result) -> str | None:
    """Returns the consent link when the connector needs the user's consent, None otherwise."""
    if not result.isError:
        return None
    for block in result.content:
        try:
            error = json.loads(getattr(block, "text", ""))
        except json.JSONDecodeError:
            continue
        if isinstance(error, dict) and error.get("code") == CONSENT_REQUIRED:
            return error.get("data", {}).get("url")
    raise RuntimeError(f"The Outlook tool failed: {result.content}")


async def ensure_consent(client: MultiServerMCPClient, tool: str) -> None:
    """Calls a read-only tool once. If Outlook needs consent, prints the link and waits for the user."""
    async with client.session(SERVER) as session:
        while url := consent_url(await session.call_tool(tool, {"top": 1})):
            print("Outlook needs your consent before the agent can use your mailbox. Open this link in a browser,")
            print("sign in with the same account, and allow access:\n")
            print(f"  {url}\n")
            await asyncio.to_thread(input, "Press Enter when you're done... ")
    print("✅ Outlook is connected for you.\n")


async def main() -> None:
    gateway_url, model_name, server = settings()
    request = " ".join(sys.argv[1:]) or REQUEST

    token_provider = get_bearer_token_provider(AzureCliCredential(), AI_GATEWAY_SCOPE)
    user = signed_in_user(token_provider())

    model = ChatOpenAI(
        model=model_name,
        base_url=f"{gateway_url}/default/models/openai/v1",
        api_key=token_provider,
        use_responses_api=True,
    )

    client = MultiServerMCPClient(
        {
            SERVER: {
                "transport": "streamable_http",
                "url": f"{gateway_url}/default/toolservers/{server}/mcp",
                "auth": GatewayAuth(token_provider),
            }
        },
        tool_interceptors=[report_empty_success],
    )
    tools = await client.get_tools()
    print(f"👤 {user}: model {model_name} and MCP server {server} ({len(tools)} tools) through {gateway_url}\n")

    read_tool = next((t.name for t in tools if t.name.endswith(READ_TOOLS)), None)
    if read_tool:
        await ensure_consent(client, read_tool)

    agent = create_agent(
        model,
        tools,
        system_prompt=(
            f"You're an email assistant for {user}. The Outlook tools send and read email as this user, from their "
            "own mailbox. When the user says 'me', send to their address. After you send an email, confirm the "
            "recipient and the subject in one sentence."
        ),
    )
    result = await agent.ainvoke({"messages": [{"role": "user", "content": request}]})
    for message in result["messages"]:
        for call in getattr(message, "tool_calls", None) or []:
            print(f"🔧 {call['name']}({', '.join(call['args'])})")
        if message.type == "tool":
            print(f"   ↳ {message.status}")
    print(f"\n{result['messages'][-1].text}")


if __name__ == "__main__":
    asyncio.run(main())
