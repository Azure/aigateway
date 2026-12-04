"""OpenAI samples pass a refreshing provider rather than a captured access token."""
import importlib.util
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


class ClientConfigured(Exception):
    pass


@pytest.mark.parametrize("access_token", ["delegated-token", ""])
def test_hosted_agent_local_credential_requests_a_delegated_scope(access_token):
    path = Path(__file__).parents[2] / "16-foundry-hosted-agent/infra/src/gateway-agent/main.py"
    spec = importlib.util.spec_from_file_location("hosted_agent_sample", path)
    sample = importlib.util.module_from_spec(spec)
    modules = {
        "mcp": SimpleNamespace(Client=object),
        "agent_framework": SimpleNamespace(Agent=object),
        "agent_framework.openai": SimpleNamespace(OpenAIChatClient=Mock()),
        "agent_framework_foundry_hosting": SimpleNamespace(FoundryToolbox=Mock(), ResponsesHostServer=Mock()),
        "dotenv": SimpleNamespace(load_dotenv=Mock()),
    }
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(sample)
    response = Mock(stdout=json.dumps({"accessToken": access_token, "expires_on": 2000000000}))
    with patch.object(sample.shutil, "which", return_value="az"), \
         patch.object(sample.subprocess, "run", return_value=response) as run:
        credential = sample.DelegatedGatewayCredential()
        if access_token:
            assert credential.get_token("https://ai.gateway.azure.com/Data.All").token == access_token
        else:
            with pytest.raises(RuntimeError, match="Azure CLI returned no gateway token"):
                credential.get_token("https://ai.gateway.azure.com/Data.All")
    args = run.call_args.args[0]
    assert args[args.index("--scope") + 1] == "https://ai.gateway.azure.com/Data.All"
    assert "--resource" not in args


@pytest.mark.parametrize("relative", [
    "23-streaming-responses/infra/stream.py",
    "26-embeddings/infra/embed.py",
    "26-embeddings/infra/ingest.py",
    "26-embeddings/infra/rag.py",
])
def test_samples_pass_a_refreshing_provider(relative, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "shared"))
    monkeypatch.setattr(sys, "argv", [relative])
    monkeypatch.setenv("AI_GATEWAY_URL", "https://gateway.invalid")
    monkeypatch.setenv("AI_GATEWAY_MODEL", "chat")
    provider = Mock(side_effect=["request-one", "request-two"])

    def configured(**kwargs):
        assert kwargs["api_key"]() == "request-one"
        assert kwargs["api_key"]() == "request-two"
        raise ClientConfigured()

    with patch("utils.runtime_token_provider", return_value=provider), \
         patch("openai.OpenAI", side_effect=configured):
        with pytest.raises(ClientConfigured):
            runpy.run_path(str(Path(__file__).parents[2] / relative))


@pytest.mark.parametrize("relative,args", [
    ("22-model-routing/infra/count-models.sh", []),
    ("23-streaming-responses/infra/stream-chat.sh", []),
    ("23-streaming-responses/infra/stream-burst.sh", ["chat", "1"]),
    ("27-conditional-routing/infra/count-models.sh", []),
    ("27-conditional-routing/infra/count-sessions.sh", []),
    ("28-auto-model-selection/infra/route-prompts.sh", []),
    ("29-model-failover/infra/burst.sh", []),
    ("30-agent-hooks/infra/call-tool.sh", ["search", "{}"]),
])
@pytest.mark.parametrize("failure", ["error", "empty"])
def test_shell_credentials_fail_before_http(relative, args, failure, tmp_path):
    az = tmp_path / "az"
    az.write_text(
        "#!/bin/sh\n"
        'case "$*" in *https://ai.gateway.azure.com/Data.All*) ;; *) exit 98 ;; esac\n'
        + ('echo "credential acquisition failed" >&2\nexit 17\n' if failure == "error" else "exit 0\n")
    )
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\nprintf called > "$CURL_SENTINEL"\nexit 99\n')
    az.chmod(0o755)
    curl.chmod(0o755)
    sentinel = tmp_path / "http-called"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "AI_GATEWAY_URL": "https://gateway.invalid",
        "AI_GATEWAY_MODEL": "chat",
        "CURL_SENTINEL": str(sentinel),
    }
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[2] / relative), *args],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    expected = "credential acquisition failed" if failure == "error" else "Azure CLI returned no gateway token."
    assert expected in result.stderr
    assert not sentinel.exists()
