"""Run with python3 -m unittest discover -s labs/shared/tests."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import utils


class RuntimeAccessTests(unittest.TestCase):
    def lab(self):
        lab = utils.Lab.__new__(utils.Lab)
        lab.gateway_name = "test-gateway"
        lab.workspace_id = "/subscriptions/test/resourceGroups/test/providers/Microsoft.ApiManagement/aigateways/test-gateway/workspaces/default"
        lab.signed_in_identity = Mock(return_value=("principal", "User", "test-user"))
        lab.arm = Mock(side_effect=lambda _method, path, **_kwargs:
                       {"value": []} if path.endswith("/roleAssignments") else {"id": path})
        lab.deploy = Mock(return_value={"roleAssignmentId": "created-assignment"})
        return lab

    def test_authorize_uses_asset_specific_role_and_scope(self):
        for target, name, role, scope, resource in (
            ("alias", "chat", "models", "alias", "aliases"),
            ("server", "learn", "tools", "mcp", "toolServers"),
        ):
            with self.subTest(target=target):
                lab = self.lab()
                self.assertEqual(lab.authorize(**{target: name}), ("created-assignment", True))
                asset_id = f"{lab.workspace_id}/{resource}/{name}"
                self.assertEqual(lab.arm.call_args_list, [
                    call("GET", asset_id),
                    call("GET", f"{asset_id}/providers/Microsoft.Authorization/roleAssignments",
                         api_version=utils.ROLES_API, params={"$filter": "principalId eq 'principal'"}),
                ])
                self.assertEqual(lab.deploy.call_args.kwargs, {
                    "gatewayName": "test-gateway", "principalId": "principal", "principalType": "User",
                    "role": role, "scope": scope, "scopeName": name,
                })

    def test_existing_exact_assignment_is_preserved(self):
        lab = self.lab()
        assignment = {
            "id": "existing-assignment",
            "properties": {
                "scope": f"{lab.workspace_id}/aliases/chat",
                "principalId": "principal",
                "roleDefinitionId": "/providers/Microsoft.Authorization/roleDefinitions/a6b68e3d-a1f0-4c60-8678-237c050cf4ea",
            },
        }
        lab.arm.side_effect = lambda _method, path, **_kwargs: (
            {"value": [assignment]} if path.endswith("/roleAssignments") else {"id": path}
        )
        self.assertEqual(lab.authorize(alias="chat"), ("existing-assignment", False))
        lab.deploy.assert_not_called()
        assignment["properties"]["scope"] = lab.workspace_id
        self.assertEqual(lab.authorize(alias="chat"), ("created-assignment", True))

    def test_invalid_or_unpublished_asset_does_not_create_assignment(self):
        for target in ({}, {"alias": "chat", "server": "learn"}, {"alias": ""}, {"alias": "a/b"}):
            with self.subTest(target=target):
                lab = self.lab()
                with self.assertRaises(ValueError):
                    lab.authorize(**target)
                lab.arm.assert_not_called()
                lab.deploy.assert_not_called()
        lab = self.lab()
        lab.arm.side_effect = None
        lab.arm.return_value = None
        with self.assertRaisesRegex(RuntimeError, "Publish aliases/chat"):
            lab.authorize(alias="chat")
        lab.arm.assert_called_once_with("GET", f"{lab.workspace_id}/aliases/chat")
        lab.signed_in_identity.assert_not_called()
        lab.deploy.assert_not_called()

    def test_runtime_token_uses_cli_scope_and_refreshes_without_keys(self):
        utils._runtime_tokens.clear()
        lab = self.lab()
        lab.credential = Mock()
        az = Mock(side_effect=({"accessToken": "first-token", "expires_on": 1000},
                               {"accessToken": "refreshed-token", "expires_on": 2000}))
        with patch("utils.az", az):
            provider = utils.runtime_token_provider()
            with patch("utils.time.time", return_value=100):
                self.assertEqual(provider(), "first-token")
                self.assertEqual(lab.runtime_token(), "first-token")
            with patch("utils.time.time", return_value=750):
                self.assertEqual(utils.runtime_token(), "refreshed-token")
        self.assertEqual(az.call_args_list, [call("account", "get-access-token", "--scope", utils.AIGW_DELEGATED_SCOPE)] * 2)
        self.assertNotIn("--resource", str(az.call_args_list))
        lab.credential.get_token.assert_not_called()
        lab.arm.assert_not_called()


class McpTokenTests(unittest.TestCase):
    def test_session_and_requests_refresh_tokens_and_keep_protocol_headers(self):
        init = Mock(headers={"mcp-session-id": "session"})
        init.json.return_value = {"result": {"protocolVersion": "2025-03-26"}}
        notification = Mock()
        result = Mock(headers={})
        result.json.return_value = {"result": {"tools": []}}
        sent = []

        def post(_url, **kwargs):
            sent.append(dict(kwargs["headers"]))
            return (init, notification, result)[len(sent) - 1]

        provider = Mock(side_effect=("first", "second", "third"))
        with patch("utils.requests.post", side_effect=post):
            headers, _ = utils.mcp_session("https://test/mcp", provider)
            self.assertEqual(utils.mcp_request(
                "https://test/mcp", headers, "tools/list", token_provider=provider,
            ), {"result": {"tools": []}})
        self.assertEqual([header["Authorization"] for header in sent],
                         ["Bearer first", "Bearer second", "Bearer third"])
        self.assertEqual(sent[2]["Mcp-Session-Id"], "session")
        self.assertEqual(sent[2]["MCP-Protocol-Version"], "2025-03-26")
        self.assertEqual(headers["Authorization"], "Bearer second")

    def test_rejected_initialization_notification_stops_session(self):
        init = Mock(headers={})
        init.json.return_value = {"result": {"protocolVersion": "2025-03-26"}}
        notification = Mock()
        notification.raise_for_status.side_effect = requests.HTTPError("403")
        with patch("utils.requests.post", side_effect=(init, notification)):
            with self.assertRaises(requests.HTTPError):
                utils.mcp_session("https://test/mcp", lambda: "token")


if __name__ == "__main__":
    unittest.main()
