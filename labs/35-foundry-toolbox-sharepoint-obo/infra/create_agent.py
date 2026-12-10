"""Lab 35: wires the Foundry agent to the gateway's SharePoint MCP server, after the infrastructure exists.

azd runs this script after each "azd up" or "azd provision" (the postprovision hook in azure.yaml), and the Terraform
track runs it after "terraform apply". Every step checks what exists first, so running it again is harmless:

1. Adds a client secret to the toolbox app and creates the project's OAuth 2.0 connection, sharepoint-docs-gateway,
   which signs each user in and calls the gateway's MCP server with a token issued to that user. The secret goes
   straight from Microsoft Entra ID into the connection: it's never printed or saved.
2. Adds the connection's redirect URI to the toolbox app.
3. Creates the toolbox sharepoint-tools from agent/toolbox.json, with the connection as its only tool.
4. Creates the connection sharepoint-tools-v1, which lets the agent call version 1 of the toolbox as the user.
5. Creates a version of the agent sharepoint-docs-agent from agent/agent.json.

It reads FOUNDRY_PROJECT_ENDPOINT, AZURE_AI_PROJECT_ID, and TOOLBOX_APP_ID from the environment, and calls the
Azure CLI as the signed-in user. It needs Python 3.10 or later and no packages.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent / "agent"
ARM_API = "2025-06-01"
OAUTH_CONNECTION = "sharepoint-docs-gateway"
TOOLBOX = "sharepoint-tools"
TOOLBOX_VERSION = "1"
TOOLBOX_CONNECTION = f"{TOOLBOX}-v{TOOLBOX_VERSION}"
AGENT = "sharepoint-docs-agent"
GATEWAY_SCOPES = ["https://ai.gateway.azure.com/Data.All", "offline_access"]
# The Copilot harness is in preview: creating its agents needs this opt-in header.
HARNESS_PREVIEW = "Foundry-Features=MicrosoftCopilot=V1Preview"

AZ = shutil.which("az") or "az"


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"🚨 Set {name} first: azd sets it after the deployment, and the Terraform track exports it.")
    return value


def az(*args, check=True):
    result = subprocess.run([AZ, *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        sys.exit(f"🚨 az {args[0]} {args[1] if len(args) > 1 else ''} failed: {result.stderr.strip()}")
    return result


def rest(method, url, body=None, resource=None, headers=None, check=True):
    """Calls az rest. The body goes through a private temporary file, so it never shows in the process list."""
    args = ["rest", "--method", method, "--url", url, "--output", "json"]
    if resource:
        args += ["--resource", resource]
    if headers:
        args += ["--headers", *headers]
    path = None
    try:
        if body is not None:
            fd, path = tempfile.mkstemp(suffix=".json")
            with os.fdopen(fd, "w") as f:
                json.dump(body, f)
            args += ["--body", f"@{path}"]
        result = az(*args, check=False)
    finally:
        if path:
            os.remove(path)
    if result.returncode != 0:
        if check:
            sys.exit(f"🚨 {method.upper()} {url.split('?')[0]} failed: {result.stderr.strip()}")
        return None
    return json.loads(result.stdout) if result.stdout.strip() else {}


def wait_for_project(project_endpoint, resource, minutes=10):
    """A new project can answer 404 "Project not found" for a few minutes. Wait until it answers."""
    start = time.time()
    while True:
        result = az("rest", "--method", "get", "--url", f"{project_endpoint}/toolboxes?api-version=v1",
                    "--resource", resource, "--output", "none", check=False)
        if result.returncode == 0 or "Project not found" not in result.stderr:
            return
        if time.time() - start > minutes * 60:
            sys.exit(f"🚨 {project_endpoint} still answers 404 \"Project not found\" after {minutes} minutes. If a "
                     "Foundry resource with the same name was purged recently, recreate the resource with another name.")
        print(f"⏳ Waiting for the new Foundry project · {round(time.time() - start)} s", flush=True)
        time.sleep(30)


def main():
    project_endpoint = env("FOUNDRY_PROJECT_ENDPOINT").rstrip("/")
    project_id = env("AZURE_AI_PROJECT_ID")
    app_id = env("TOOLBOX_APP_ID")
    tenant = az("account", "show", "--query", "tenantId", "--output", "tsv").stdout.strip()
    arm = f"https://management.azure.com{project_id}/connections"
    foundry = "https://ai.azure.com"

    # 1. The OAuth 2.0 connection to the gateway's MCP server. Its target is the server's MCP endpoint.
    connection_url = f"{arm}/{OAUTH_CONNECTION}?api-version={ARM_API}"
    if rest("get", connection_url, check=False):
        print(f"✅ The connection {OAUTH_CONNECTION} exists")
    else:
        mcp_endpoint = env("MCP_ENDPOINT")
        secret = az("ad", "app", "credential", "reset", "--id", app_id, "--append",
                    "--display-name", "foundry-toolbox", "--years", "1",
                    "--query", "password", "--output", "tsv").stdout.strip()
        login = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
        rest("put", connection_url, body={"properties": {
            "category": "RemoteTool",
            "authType": "OAuth2",
            "target": mcp_endpoint,
            "authorizationUrl": f"{login}/authorize",
            "tokenUrl": f"{login}/token",
            "refreshUrl": f"{login}/token",
            "scopes": GATEWAY_SCOPES,
            "credentials": {"clientId": app_id, "clientSecret": secret},
        }})
        del secret
        print(f"🔐 Created the connection {OAUTH_CONNECTION} with a new client secret of the toolbox app")

    # 2. The connection's redirect URI, which Foundry creates, must be a redirect URI of the toolbox app.
    redirect = rest("get", connection_url)["properties"]["redirectUrl"]
    uris = json.loads(az("ad", "app", "show", "--id", app_id, "--query", "web.redirectUris", "--output", "json").stdout)
    if redirect in uris:
        print("✅ The toolbox app has the connection's redirect URI")
    else:
        az("ad", "app", "update", "--id", app_id, "--web-redirect-uris", *uris, redirect)
        print(f"🌐 Added the redirect URI {redirect} to the toolbox app")

    # 3. The toolbox, created once: each new version would need a new connection for the agent.
    wait_for_project(project_endpoint, foundry)
    toolbox_url = f"{project_endpoint}/toolboxes/{TOOLBOX}"
    if rest("get", f"{toolbox_url}?api-version=v1", resource=foundry, check=False):
        print(f"✅ The toolbox {TOOLBOX} exists")
    else:
        toolbox = json.loads((AGENT_DIR / "toolbox.json").read_text())
        created = rest("post", f"{toolbox_url}/versions?api-version=v1", body=toolbox, resource=foundry)
        print(f"🔧 Created the toolbox {TOOLBOX}, version {created['version']}")
    toolbox_endpoint = f"{toolbox_url}/versions/{TOOLBOX_VERSION}/mcp?api-version=v1"

    # 4. The connection that lets the agent call the toolbox with the user's Microsoft Entra token.
    rest("put", f"{arm}/{TOOLBOX_CONNECTION}?api-version={ARM_API}", body={"properties": {
        "category": "RemoteTool",
        "authType": "UserEntraToken",
        "audience": foundry,
        "target": toolbox_endpoint,
        "metadata": {"type": "toolbox_MCP", "toolboxName": TOOLBOX, "toolboxVersion": TOOLBOX_VERSION},
    }})
    print(f"🔌 The connection {TOOLBOX_CONNECTION} points to {toolbox_endpoint}")

    # 5. A version of the agent, from agent/agent.json with the project's endpoint filled in. The first version creates
    #    the agent. An unchanged definition returns the latest version instead of adding one.
    definition = (AGENT_DIR / "agent.json").read_text().replace("${FOUNDRY_PROJECT_ENDPOINT}", project_endpoint)
    version = rest("post", f"{project_endpoint}/agents/{AGENT}/versions?api-version=v1", body=json.loads(definition),
                   resource=foundry, headers=[HARNESS_PREVIEW])
    print(f"🤖 Agent {AGENT}, version {version['version']}: {version['status']}")
    print(f"🌐 Responses endpoint: {project_endpoint}/agents/{AGENT}/endpoint/protocols/openai/responses?api-version=v1")


if __name__ == "__main__":
    main()
