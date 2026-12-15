"""Run with python -m unittest discover -s labs/11-entra-rbac/tests."""

import os
from pathlib import Path
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "infra" / "assign-roles.sh"
GATEWAY_ID = "/subscriptions/test/resourceGroups/rg/providers/Microsoft.ApiManagement/aigateways/gateway"
STUB = r"""
az() {
  printf 'az %s\n' "$*" >&2
  case "$1 $2 $3" in
    "aigateway show -g") printf '%s\n' "$TEST_GATEWAY_ID" ;;
    "ad signed-in-user show") printf 'test-principal\n' ;;
    "role assignment create"|"role assignment list") ;;
    *) return 2 ;;
  esac
}
source "$TEST_SCRIPT" "$@"
"""


class AliasScopeTests(unittest.TestCase):
    def run_helper(self, *args, alias="only-this-alias"):
        env = os.environ | {
            "RG": "rg", "GATEWAY": "gateway", "AI_GATEWAY_MODEL": alias,
            "TEST_SCRIPT": str(SCRIPT), "TEST_GATEWAY_ID": GATEWAY_ID,
        }
        return subprocess.run(
            ["bash", "-c", STUB, "test", *args], env=env,
            capture_output=True, text=True, timeout=10,
        )

    def test_default_models_grant_is_alias_scoped(self):
        result = self.run_helper("models")
        self.assertEqual(result.returncode, 0, result.stderr)
        create = next(line for line in result.stderr.splitlines() if "assignment create" in line)
        self.assertIn(f"--scope {GATEWAY_ID}/workspaces/default/aliases/only-this-alias", create)

    def test_tools_grant_targets_only_the_explicit_server(self):
        result = self.run_helper("tools", "mcp:only-this-server", alias="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--scope {GATEWAY_ID}/workspaces/default/toolServers/only-this-server", result.stderr)

    def test_missing_alias_does_not_fall_back_to_workspace(self):
        result = self.run_helper("models", alias="")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("assignment create", result.stderr)


if __name__ == "__main__":
    unittest.main()
