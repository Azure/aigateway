import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import httpx


spec = importlib.util.spec_from_file_location(
    "list_tools", Path(__file__).parents[1] / "infra" / "list_tools.py"
)
client_sample = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client_sample)


class GatewayAuthTests(unittest.TestCase):
    def test_requests_refresh_the_bearer_credential_without_key_headers(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={})

        provider = Mock(side_effect=["first-token", "refreshed-token"])
        with httpx.Client(
            auth=client_sample.GatewayAuth(provider),
            transport=httpx.MockTransport(respond),
        ) as client:
            client.post("https://gateway.example/default/toolservers/learn/mcp")
            client.post("https://gateway.example/default/toolservers/learn/mcp")

        self.assertEqual(
            [request.headers["Authorization"] for request in requests],
            ["Bearer first-token", "Bearer refreshed-token"],
        )
        for request in requests:
            self.assertNotIn("api-key", request.headers)
            self.assertNotIn("x-api-key", request.headers)

    def test_credential_failure_never_falls_back_to_an_environment_key(self):
        provider = Mock(side_effect=RuntimeError("Credential unavailable"))
        transport = Mock()
        with patch.dict("os.environ", {"AI_GATEWAY_API_KEY": "unused-key"}):
            with httpx.Client(
                auth=client_sample.GatewayAuth(provider),
                transport=httpx.MockTransport(transport),
            ) as client:
                with self.assertRaisesRegex(RuntimeError, "Credential unavailable"):
                    client.post("https://gateway.example/default/toolservers/learn/mcp")
        transport.assert_not_called()


if __name__ == "__main__":
    unittest.main()
