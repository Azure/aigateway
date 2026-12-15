"""Offline checks for refreshable model and MCP authentication."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx
import httpx2
from agent_framework.openai import OpenAIChatClient
from langchain_openai import ChatOpenAI
from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
import gateway_auth


class GatewayAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_model_clients_refresh_for_each_request(self):
        requests = []

        async def respond(client, request, **kwargs):
            requests.append(request)
            return httpx2.Response(200, request=request, json={
                "id": "resp_offline", "object": "response", "created_at": 1, "status": "completed", "model": "alias",
                "output": [{"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "text": "offline", "annotations": []}]}],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "offline"},
                             "finish_reason": "stop"}],
            })

        endpoint = "https://gateway.example/default/models/openai/v1"
        with patch.object(gateway_auth, "token_provider", side_effect=[f"token-{i}" for i in range(6)]), \
                patch.object(httpx2.AsyncClient, "send", respond):
            async with AsyncOpenAI(base_url=endpoint, api_key=gateway_auth.async_token_provider) as client:
                for _ in range(2):
                    await client.responses.create(model="alias", input="ping")
            framework = OpenAIChatClient(model="alias", base_url=endpoint, api_key=gateway_auth.async_token_provider)
            for _ in range(2):
                await framework.get_response("ping")
            langchain = ChatOpenAI(model="alias", base_url=endpoint, api_key=gateway_auth.token_provider,
                                   use_responses_api=True)
            for _ in range(2):
                await langchain.ainvoke("ping")
        self.assertEqual([request.headers["Authorization"] for request in requests],
                         [f"Bearer token-{i}" for i in range(6)])
        self.assertTrue(all("api-key" not in request.headers for request in requests))

    async def test_mcp_refreshes_on_each_request_and_reconnection(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={})

        with patch.object(gateway_auth, "token_provider", side_effect=["first", "refreshed", "reconnected"]):
            for count in (2, 1):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(respond), auth=gateway_auth.GatewayAuth()
                ) as client:
                    for _ in range(count):
                        await client.post("https://gateway.example/default/toolservers/learn/mcp")
        self.assertEqual(
            [request.headers["Authorization"] for request in requests],
            ["Bearer first", "Bearer refreshed", "Bearer reconnected"],
        )
        self.assertTrue(all("api-key" not in request.headers for request in requests))

    async def test_async_model_callback_obtains_current_token(self):
        with patch.object(gateway_auth, "token_provider", side_effect=["first", "refreshed"]):
            self.assertEqual(await gateway_auth.async_token_provider(), "first")
            self.assertEqual(await gateway_auth.async_token_provider(), "refreshed")

    async def test_credential_errors_do_not_fall_back(self):
        with patch.object(gateway_auth, "token_provider", side_effect=RuntimeError("credential unavailable")):
            with self.assertRaisesRegex(RuntimeError, "credential unavailable"):
                await gateway_auth.async_token_provider()
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200)),
                auth=gateway_auth.GatewayAuth(),
            ) as client:
                with self.assertRaisesRegex(RuntimeError, "credential unavailable"):
                    await client.post("https://gateway.example/default/toolservers/learn/mcp")


if __name__ == "__main__":
    unittest.main()
