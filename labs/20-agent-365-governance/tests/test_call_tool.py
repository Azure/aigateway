"""Run with python3 -m unittest discover -s labs/20-agent-365-governance/tests."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


INFRA = Path(__file__).resolve().parents[1] / "infra"


class CallToolAuthTests(unittest.TestCase):
    def commands(self):
        yield ["bash", str(INFRA / "call-tool.sh")]
        if shutil.which("pwsh"):
            yield ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(INFRA / "call-tool.ps1")]

    def run_client(self, command, url, credentials):
        env = os.environ.copy()
        env.pop("AI_GATEWAY_TOKEN", None)
        env.pop("AI_GATEWAY_API_KEY", None)
        env.update(AI_GATEWAY_URL=url, **credentials)
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=30, check=False)

    def test_entra_and_explicit_api_key_clients_complete_handshake(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((message["method"], self.headers.get("Authorization")))
                if message["method"] == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                result = (
                    {"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "test", "version": "1"}}
                    if message["method"] == "initialize"
                    else {"tools": [{"name": "test_tool", "inputSchema": {"type": "object"}}]}
                )
                body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            for command in self.commands():
                for variable in ("AI_GATEWAY_TOKEN", "AI_GATEWAY_API_KEY"):
                    with self.subTest(client=command[0], credential=variable):
                        requests.clear()
                        result = self.run_client(command, url, {variable: "test-credential"})
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertIn("test_tool", result.stdout)
                        self.assertEqual(
                            requests,
                            [(method, "Bearer test-credential") for method in (
                                "initialize", "notifications/initialized", "tools/list"
                            )],
                        )
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_missing_and_ambiguous_credentials_fail_before_connecting(self):
        for command in self.commands():
            for credentials, message in (
                ({}, "Set"),
                ({"AI_GATEWAY_TOKEN": "token", "AI_GATEWAY_API_KEY": "key"}, "not both"),
            ):
                with self.subTest(client=command[0], credentials=list(credentials)):
                    result = self.run_client(command, "http://127.0.0.1:1", credentials)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()
