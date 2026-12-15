"""Run with python -m unittest discover -s labs/14-otel-chargeback/tests."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "chargeback_report", Path(__file__).resolve().parents[1] / "infra" / "chargeback_report.py"
)
REPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPORT)


class EntraChargebackTests(unittest.TestCase):
    def row(self, principal):
        return {
            "Tenant": "tenant", "ObjectId": principal, "ClientApp": "shared-client",
            "Model": "test-model", "Requests": 1, "FailedRequests": 0,
            "RequestsWithoutUsage": 0, "InputTokens": 100, "CachedInputTokens": 0,
            "OutputTokens": 50, "GatewayCost": 0.001, "Currency": "USD",
        }

    def run_report(self, rows, extra_args=()):
        output = io.StringIO()
        prices = json.dumps({
            "currency": "USD",
            "models": {"test-model": {"input": 1, "output": 2}},
        })
        with patch.object(REPORT, "load_usage", return_value=rows), \
                patch.object(Path, "read_text", return_value=prices), \
                patch("sys.argv", ["chargeback_report.py", "usage.json", "prices.json", *extra_args]), \
                contextlib.redirect_stdout(output):
            REPORT.main()
        return output.getvalue()

    def test_default_grouping_separates_principals_of_the_same_client(self):
        output = self.run_report([self.row("alice"), self.row("bob"), self.row("alice")])
        lines = output.splitlines()
        alice = next(line.split() for line in lines if "alice" in line)
        bob = next(line.split() for line in lines if "bob" in line)
        self.assertEqual(alice[:4], ["tenant", "alice", "shared-client", "2"])
        self.assertEqual(bob[:4], ["tenant", "bob", "shared-client", "1"])
        self.assertIn("Total: 450 tokens", output)

    def test_explicit_key_comparison_remains_available_to_lab_10(self):
        rows = [self.row("alice"), self.row("bob")]
        for row in rows:
            row["ApiKeyId"] = "comparison-key"
        output = self.run_report(rows, ["--by", "ApiKeyId"])
        result = next(line.split() for line in output.splitlines() if line.startswith("comparison-key"))
        self.assertEqual(result[:2], ["comparison-key", "2"])


if __name__ == "__main__":
    unittest.main()
