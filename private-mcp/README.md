# Private Entra-protected MCP server

A minimal, deployable **MCP server that authenticates callers with Microsoft Entra** — the *downstream* half of the OBO story in [sample 19](../). The hosted agent exchanges the caller's token On-Behalf-Of the user for a token scoped to *this* server, then calls it directly (no toolbox). This server validates that Entra token and runs its tools **as the user**.

## Why this exists: OBO avoids per-call consent

| Approach | User experience at call time |
| --- | --- |
| Toolbox + managed-identity / identity-passthrough MCP | Foundry raises an **interactive consent prompt** (`oauth_consent_request`) the first time each user hits the tool |
| **OBO (this sample)** | **No prompt.** Consent is granted **once, up front** — an admin consents to the agent app's delegated permission to this MCP. At runtime the agent silently exchanges the caller's token, so tools just work |

This server is the target that makes the OBO chain concrete: something you own, deployed to Azure, that trusts Entra tokens.

## What it is

- A **pure resource server** built on the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (`FastMCP`). It only *verifies* bearer tokens (issuer, audience, RS256 signature via the tenant's JWKS) — it implements **no** OAuth authorize/register/token endpoints. Microsoft Entra is the authority.
- Serves streamable HTTP at **`/mcp`** and publishes protected-resource metadata at `/.well-known/oauth-protected-resource`.
- Ships two trivial tools: `whoami()` (returns the validated caller identity — proves the *user's* identity flowed through) and `echo(text)`.

See [src/server.py](src/server.py). Token validation is done with `PyJWT` + `PyJWKClient`; the `EntraTokenVerifier` returns an `AccessToken` on success and `None` on any failure (the SDK contract).

## Step 1: Register the two Entra apps (App A + App B)

This MCP needs **App A** (its own identity — exposes the `Mcp.Access` scope tokens
are validated against) and **App B** (the client the agent uses for the OBO swap).
Creating them, plus the one-time consent that makes runtime calls consent-free
(Flow A admin-consent **or** Flow B pre-authorize), is covered once — with exact
`az` / Graph commands — in the parent **[SETUP.md](../SETUP.md) steps 1–3**. Do
that, then come back here to deploy.

> **Why two apps, and why the consent step is the whole point:** see the
> [README](../README.md#mini-glossary-if-these-terms-are-new). Without the step-3
> consent, the OBO exchange fails with `AADSTS65001` (consent required) instead of
> returning a token.

## Step 2: Deploy this server to Azure Container Apps

From this `private-mcp/` directory, with the [azd Foundry extensions](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd) installed and `azd auth login` done:

```bash
# App-registration values (App A):
azd env set MCP_TENANT_ID   <tenant-guid>
azd env set MCP_AUDIENCE    api://<mcp-app-id>
azd env set MCP_REQUIRED_SCOPE Mcp.Access        # optional; enforces the scope

# First deploy (MCP_PUBLIC_URL not known yet — set a placeholder or leave empty):
azd up
```

`azd up` provisions an Azure Container App from [src/Dockerfile](src/Dockerfile) and prints the app's public URL. Set that URL and redeploy so the protected-resource metadata advertises the correct resource:

```bash
azd env set MCP_PUBLIC_URL https://<app>.<region>.azurecontainerapps.io
azd deploy
```

Your MCP endpoint is now `https://<app>.<region>.azurecontainerapps.io/mcp`.

> Container Apps is used here for a simple public HTTPS endpoint. You can host the same container on **App Service**, **Container Instances**, or **AKS** instead — only the deploy step changes.
>
> "Private" here means **Entra-token-protected**, not network-isolated. To also restrict network access (VNet / private endpoints / IP allowlist), layer that on at the Container App / ingress level; it's independent of the token validation shown here.

## Step 3: Point sample 19 at this MCP

In the [agent's `.env`](../src/agent-framework-agent-with-direct-mcp-obo-exchange-responses/.env.example):

```
OBO_TENANT_ID=<tenant-guid>
OBO_CLIENT_ID=<App B application (client) id>
OBO_CLIENT_SECRET=<App B client secret>

MCP_SERVER_URL=https://<app>.<region>.azurecontainerapps.io/mcp
MCP_TOKEN_SCOPE=api://<mcp-app-id>/.default
```

`MCP_TOKEN_SCOPE` uses `/.default` so the OBO exchange requests all statically-consented permissions for App A — including the `Mcp.Access` you approved in [SETUP.md](../SETUP.md) step 3.

## Test the MCP directly (optional)

You can exercise the server without the agent by sending a token for App A's audience. This confirms deploy + validation before wiring the agent:

```bash
# A token whose audience is App A. (Getting a *delegated* token outside the OBO
# flow requires an interactive sign-in against App B; for a quick liveness check
# an app-only token for the audience also validates, though whoami will show the
# app, not a user.)
TOKEN=$(az account get-access-token --resource api://<mcp-app-id> --query accessToken -o tsv)

# MCP handshake (initialize) — expect a 200 with a session id, not 401.
curl -i -X POST "https://<app>.<region>.azurecontainerapps.io/mcp" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

A request with **no** token returns `401`; a valid token returns the MCP handshake response.

## Run locally (optional)

```bash
python -m venv .venv && . .venv/Scripts/activate   # Windows bash; use bin/activate on *nix
pip install -r src/requirements.txt
cp src/.env.example src/.env    # fill in the values
cd src && python server.py       # serves on http://0.0.0.0:8000/mcp
```

Local validation of the token still hits Entra's public JWKS, so you need a real token for App A's audience to get past `401`.

## Troubleshooting

- **`401` on every call.** No/invalid token, or the token's `aud` ≠ `MCP_AUDIENCE`, or `iss` ≠ the tenant. Decode the token at [jwt.ms](https://jwt.ms) and compare `aud`/`iss`.
- **`403 insufficient_scope`.** `MCP_REQUIRED_SCOPE` is set but the token lacks it. Ensure App B was granted (and admin-consented) that delegated scope, and that `MCP_TOKEN_SCOPE` requests it.
- **Agent-side `AADSTS65001` (consent required).** The step-3 consent (Flow A admin-consent **or** Flow B pre-authorize) wasn't done — see [SETUP.md](../SETUP.md) step 3.
- **Agent-side `AADSTS500011` / audience errors.** `MCP_TOKEN_SCOPE` doesn't match App A's Application ID URI.
