"""Refresh Microsoft Entra credentials for model and MCP requests."""

import httpx
from azure.identity import DefaultAzureCredential, get_bearer_token_provider

credential = DefaultAzureCredential()
token_provider = get_bearer_token_provider(credential, "https://ai.gateway.azure.com/.default")


async def async_token_provider() -> str:
    return token_provider()


class GatewayAuth(httpx.Auth):
    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {token_provider()}"
        yield request
