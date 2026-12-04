"""Exercise the first-call clients without Azure or model inference."""

import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from azure.core.credentials import AccessToken

INFRA = Path(__file__).resolve().parents[1] / "infra"


class FirstCallTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers.get("Authorization"), self.headers.get("api-key")))
                result = (
                    {"id": "test-response", "object": "response", "model": message["model"],
                     "output": [{"type": "message", "id": "message", "role": "assistant", "status": "completed",
                                 "content": [{"type": "output_text", "text": "Test reply", "annotations": []}]}]}
                    if self.path.endswith("/responses")
                    else {"id": "test-chat", "object": "chat.completion", "created": 0, "model": message["model"],
                          "choices": [{"index": 0, "finish_reason": "stop",
                                       "message": {"role": "assistant", "content": "Test reply"}}],
                          "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
                )
                body = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def commands(self):
        yield ["bash", str(INFRA / "call-model.sh")]
        if shutil.which("pwsh"):
            yield ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(INFRA / "call-model.ps1")]

    def environment(self):
        return {**os.environ, "AI_GATEWAY_URL": self.url, "AI_GATEWAY_MODEL": "chat",
                "AI_GATEWAY_API_KEY": "must-not-be-sent"}

    def test_shell_clients_use_only_the_explicit_entra_token(self):
        for command in self.commands():
            with self.subTest(client=command[0]):
                self.requests.clear()
                env = {**self.environment(), "AI_GATEWAY_TOKEN": "test-entra-token"}
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(self.requests), 2)
                self.assertTrue(all(auth == "Bearer test-entra-token" and key is None
                                    for _, auth, key in self.requests))
                self.assertNotIn("test-entra-token", result.stdout + result.stderr)

    def test_shell_clients_do_not_fall_back_to_a_key(self):
        for command in self.commands():
            with self.subTest(client=command[0]):
                env = self.environment()
                env.pop("AI_GATEWAY_TOKEN", None)
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AI_GATEWAY_TOKEN", result.stderr)
                self.assertEqual(self.requests, [])
                self.assertNotIn("must-not-be-sent", result.stdout + result.stderr)

    def test_python_sdk_refreshes_its_token_for_each_api(self):
        class Credential:
            calls = 0

            def get_token(self, *scopes, **_kwargs):
                self.calls += 1
                self.scopes = scopes
                return AccessToken(f"token-{self.calls}", int(time.time()) + 30)

        credential = Credential()
        output = io.StringIO()
        with patch.dict(os.environ, self.environment()):
            with patch("azure.identity.DefaultAzureCredential", return_value=credential):
                with contextlib.redirect_stdout(output):
                    runpy.run_path(str(INFRA / "first-call.py"), run_name="__main__")
        self.assertEqual(credential.scopes, ("https://ai.gateway.azure.com/.default",))
        self.assertEqual([(path.rsplit("/", 1)[-1], auth, key) for path, auth, key in self.requests], [
            ("responses", "Bearer token-1", None),
            ("completions", "Bearer token-2", None),
        ])
        self.assertIn("Test reply", output.getvalue())
        self.assertNotIn("token-", output.getvalue())
        self.assertNotIn("must-not-be-sent", output.getvalue())


if __name__ == "__main__":
    unittest.main()
