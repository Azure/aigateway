"""The TypeSafe adapter refreshes its one inbound credential on every request."""
import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch

import httpx2
import pytest
from typesafe_sdk import Noul, TypeSafeAPIError


def test_refreshes_the_bearer_token_without_adding_a_key_header(monkeypatch):
    path = Path(__file__).parents[1] / "infra/triage.py"
    spec = importlib.util.spec_from_file_location("triage_sample", path)
    sample = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sample)
    monkeypatch.setenv("AI_GATEWAY_URL", "https://gateway.invalid")
    provider = Mock(side_effect=["initial-token", "request-one", "request-two"])
    seen = []

    def respond(request):
        seen.append((request.headers["Authorization"], request.headers.get("api-key")))
        return httpx2.Response(400, json={"error": {"message": "test denial"}})

    http = httpx2.Client
    with patch.object(sample, "runtime_token_provider", return_value=provider), \
         patch.object(sample.httpx2, "Client", side_effect=lambda **kw: http(
             transport=httpx2.MockTransport(respond), **kw)):
        with sample.make_client() as client:
            for _ in range(2):
                with pytest.raises(TypeSafeAPIError):
                    client.system_one(state={}, questions={"urgent": Noul(instructions="Urgent?")})

    assert seen == [("Bearer request-one", None), ("Bearer request-two", None)]
