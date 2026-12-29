"""Calls a model through AI Gateway with the OpenAI Python SDK: once with the Responses API and once with
Chat Completions. A Microsoft Entra token provider refreshes the caller's credential before it expires.

Usage:
  uv pip install -r requirements.txt
  # Without uv: python -m pip install -r requirements.txt
  export AI_GATEWAY_URL="<gateway-url>"
  export AI_GATEWAY_MODEL="<model-name>"
  python first-call.py
"""

import os

from openai import OpenAI
from azure.identity import DefaultAzureCredential, get_bearer_token_provider

gateway_url = os.environ["AI_GATEWAY_URL"].rstrip("/")
model = os.environ["AI_GATEWAY_MODEL"]

client = OpenAI(
    base_url=f"{gateway_url}/default/models/openai/v1",
    api_key=get_bearer_token_provider(DefaultAzureCredential(), "https://ai.gateway.azure.com/.default"),
)

response = client.responses.create(
    model=model,
    input="Write a one-sentence status update.",
)
print(f"Responses API:    {response.output_text}")

completion = client.chat.completions.create(
    model=model,
    messages=[{"role": "user", "content": "Describe an AI gateway in one sentence."}],
)
print(f"Chat Completions: {completion.choices[0].message.content}")
print(f"Tokens used:      {completion.usage.total_tokens if completion.usage else 'n/a'}")
