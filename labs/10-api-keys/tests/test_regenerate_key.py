"""Run with python3 -m unittest discover -s labs/10-api-keys/tests."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


INFRA = Path(__file__).resolve().parents[1] / "infra"
TEST_KEY = "test-only-secret-value-1234"


class RegenerateKeyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.log = root / "calls.jsonl"
        az = root / "az"
        az.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['TEST_AZ_LOG'], 'a') as log:\n"
            "    log.write(json.dumps(args) + '\\n')\n"
            "if args[:3] == ['aigateway', 'api-key', 'regenerate']:\n"
            "    if os.environ.get('TEST_LOCAL_AUTH_DISABLED'):\n"
            "        print('409 LocalAuthDisabled', file=sys.stderr)\n"
            "        sys.exit(1)\n"
            "elif args[:3] == ['aigateway', 'api-key', 'list-secrets']:\n"
            f"    print({TEST_KEY!r})\n"
            "else:\n"
            "    print('Unexpected Azure command', file=sys.stderr)\n"
            "    sys.exit(1)\n"
        )
        az.chmod(0o755)
        self.env = os.environ.copy()
        self.env.pop("KEY_VAULT", None)
        self.env.update(
            PATH=str(root) + os.pathsep + os.environ["PATH"],
            RG="test-rg", GATEWAY="test-gateway", TEST_AZ_LOG=str(self.log),
        )

    def commands(self):
        yield ["bash", str(INFRA / "rotate-key.sh"), "support-bot"]
        if shutil.which("pwsh"):
            yield [
                "pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(INFRA / "rotate-key.ps1"),
                "-ResourceGroup", "test-rg", "-Gateway", "test-gateway", "-KeyName", "support-bot",
            ]

    def run_client(self, command, **env):
        self.log.unlink(missing_ok=True)
        result = subprocess.run(
            command, env=self.env | env, capture_output=True, text=True, timeout=30, check=False,
        )
        calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return result, calls

    def test_regenerates_only_single_value_and_does_not_print_secret(self):
        for command in self.commands():
            with self.subTest(client=command[0]):
                result, calls = self.run_client(command)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, [
                    ["aigateway", "api-key", "regenerate", "-g", "test-rg", "--gateway-name", "test-gateway",
                     "-n", "support-bot", "--key-type", "primary", "-o", "none"],
                    ["aigateway", "api-key", "list-secrets", "-g", "test-rg", "--gateway-name", "test-gateway",
                     "-n", "support-bot", "--query", "primaryKey", "-o", "tsv"],
                ])
                self.assertNotIn(TEST_KEY, result.stdout + result.stderr)
                self.assertIn("...1234", result.stdout)

    def test_disabled_key_access_stops_before_secret_readback(self):
        for command in self.commands():
            with self.subTest(client=command[0]):
                result, calls = self.run_client(command, TEST_LOCAL_AUTH_DISABLED="1")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("409 LocalAuthDisabled", result.stderr)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][:3], ["aigateway", "api-key", "regenerate"])

    def test_rejects_legacy_value_selection_before_azure_calls(self):
        for command in self.commands():
            extra = ["secondary"] if command[0] == "bash" else ["-KeyType", "secondary"]
            with self.subTest(client=command[0]):
                result, calls = self.run_client(command + extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
