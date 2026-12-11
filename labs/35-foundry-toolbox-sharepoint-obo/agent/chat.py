"""Chat with the Foundry agent that reads and writes SharePoint documents as you, through Azure AI Gateway.

The script signs in with your Azure CLI account and calls the agent's Responses endpoint with your Microsoft Entra ID
token. When the agent calls a SharePoint tool, the toolbox signs in to the gateway as you, and the gateway exchanges
that token on-behalf-of you for the Connector Namespace, so SharePoint sees your account. The agent asks before each
tool call: the script shows the tool and its arguments, and sends your answer back.

The first time you use the tools, you give consent twice, once for the toolbox and once for SharePoint. The script
prints each consent link, waits while you sign in and allow access, then sends your request again.

Usage:
    az login                    # as a user of the tenant, with access to the SharePoint site
    cp .env.example .env        # then fill in the values
    python chat.py [--approve-all] ["your request"]

Without a request, the script starts an interactive chat: press Enter on an empty line to quit.
"""

import argparse
import base64
import json
import os
import re
import sys

from azure.identity import AzureCliCredential, get_bearer_token_provider
from dotenv import load_dotenv
from openai import OpenAI

# The Foundry Agent Service expects a token for this audience.
FOUNDRY_SCOPE = "https://ai.azure.com/.default"
CONSENT_LINK = re.compile(r"https://[^\s\"'<>)]*consent[^\s\"'<>)]*", re.IGNORECASE)


def settings() -> tuple[str, str]:
    load_dotenv()
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "").rstrip("/")
    if not endpoint:
        sys.exit("Set FOUNDRY_PROJECT_ENDPOINT in .env or your shell. See .env.example.")
    return endpoint, os.environ.get("AGENT_NAME", "sharepoint-docs-agent")


def signed_in_user(token: str) -> str:
    """Reads the user's sign-in name from the token's claims. The script only displays it; Foundry validates it."""
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    user = claims.get("upn") or claims.get("preferred_username")
    if not user:
        sys.exit("Sign in to the Azure CLI as a user (az login). The agent acts on behalf of a user, not an app.")
    return user


def short(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def error_message(error) -> str:
    """Returns the message of a failed tool call's error, which is a string or an object with a message."""
    return error if isinstance(error, str) else getattr(error, "message", None) or str(error)


def consent_links(item) -> list[str]:
    """Returns the consent links of an output item: a consent request, or a failed tool call that needs consent."""
    if item.type == "oauth_consent_request":
        return [getattr(item, "consent_link", None) or ""]
    if item.type == "mcp_call" and getattr(item, "error", None):
        return CONSENT_LINK.findall(error_message(item.error))
    return []


def approve(item, approve_all: bool) -> bool:
    print(f"🚦 The agent wants to call {item.name}")
    print(f"   with {short(item.arguments)}")
    if approve_all:
        print("   ✅ Approved (--approve-all)")
        return True
    return input("   Approve? [y/N] ").strip().lower() in ("y", "yes")


def run(client: OpenAI, conversation: str, request: str, approve_all: bool) -> None:
    """Sends a request, answers the agent's approval requests, and handles consent, until the agent replies."""
    response = client.responses.create(conversation=conversation, input=request)
    while True:
        approvals, links = [], []
        for item in response.output:
            if item.type == "mcp_approval_request":
                approvals.append({"type": "mcp_approval_response", "approval_request_id": item.id,
                                  "approve": approve(item, approve_all)})
            elif item.type == "mcp_call":
                print(f"🔌 Called {item.name}" + (f": 🚨 {short(error_message(item.error))}" if item.error else ""))
                links += consent_links(item)
            elif item.type == "code_interpreter_call":
                print("🔧 Ran Python in the code interpreter")
            else:
                links += consent_links(item)
        if links:
            print("\n🔑 You need to give consent before the agent can use SharePoint as you. Open this link in a")
            print("   browser, sign in with the same account, and allow access:\n")
            for link in dict.fromkeys(links):
                print(f"   {link}\n")
            try:
                input("Press Enter when you're done... ")
            except EOFError:
                sys.exit("\nGive consent with the link, then run the script again.")
            response = client.responses.create(conversation=conversation, input=request)
        elif approvals:
            response = client.responses.create(conversation=conversation, input=approvals)
        else:
            break
    print(f"\n🤖 {response.output_text}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Chat with the SharePoint documents agent.")
    parser.add_argument("--approve-all", action="store_true", help="approve every tool call without asking")
    parser.add_argument("request", nargs="*", help="a single request; without one, the chat is interactive")
    args = parser.parse_args()
    endpoint, agent = settings()

    token_provider = get_bearer_token_provider(AzureCliCredential(), FOUNDRY_SCOPE)
    user = signed_in_user(token_provider())
    client = OpenAI(
        base_url=f"{endpoint}/agents/{agent}/endpoint/protocols/openai",
        api_key=token_provider,
        default_query={"api-version": "v1"},
    )
    conversation = client.conversations.create().id
    print(f"👤 {user}, chatting with the agent {agent}\n")

    if args.request:
        run(client, conversation, " ".join(args.request), args.approve_all)
        return
    while request := input("You: ").strip():
        run(client, conversation, request, args.approve_all)


if __name__ == "__main__":
    main()
