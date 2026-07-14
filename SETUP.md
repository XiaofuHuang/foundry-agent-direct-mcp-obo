# Step-by-step setup: direct MCP + Entra OBO (sample 19)

This is a **verified, end-to-end walkthrough** for sample 19 — a Foundry hosted
agent that performs a real Entra On-Behalf-Of (OBO) exchange and calls a private,
Entra-protected MCP server **as the signed-in user**, **without** a toolbox.

> **New to any of this?** Start with the [README](README.md) — it explains what
> the sample does, and what App A / App B / OBO / MCP mean, in plain words. This
> file is just the commands.

Every command below was run against a live tenant. The captured real output is in
[test-result/validation-report.md](test-result/validation-report.md); each step
here shows what to **expect** and links to the corresponding evidence. Identifiers
are examples — substitute your own.

**The flow you're building:**

```
Caller (user token for App B)
  → agent receives it in the  x-client-authorization  header
  → agent OBO-exchanges it (App B + secret) → downstream token for the MCP (App A audience)
  → agent calls the private MCP directly (no toolbox)
  → MCP validates the token and runs the tool AS THE USER
```

Two Entra app registrations are required (this is structural — see
[why below](#why-two-apps)):

- **App A** — identity of the **MCP resource** (the audience tokens are validated against).
- **App B** — the **OBO client** the agent authenticates as (needs a secret or certificate).

## Two ways to make the OBO exchange consent-free

For the agent to exchange the caller's token silently — **no per-user consent
prompt at runtime** — App B's permission to call App A's `Mcp.Access` scope must
be pre-approved. There are two ways to do that, and **this is the only difference
between them**:

| | **Flow A — admin consent** | **Flow B — preAuthorizedApplications** |
| --- | --- | --- |
| Where it's configured | a grant tied to **App B** (the client) | on **App A** (the resource) |
| Who can do it | a **tenant admin** | **App A's owner** |
| Needs tenant-admin role | **Yes** | **No** |
| Scope of trust | tenant-wide (`AllPrincipals`) | exactly the listed client(s) + scope(s) |
| Runtime effect | no consent prompt ✅ | no consent prompt ✅ |
| Use when | you don't own App A, or want a blanket grant | you own the MCP app but aren't a tenant admin |

Everything else — App A, App B, the MCP, the agent, the code, the test — is
**identical**. Steps 1, 2, 4–7 below are shared. **Step 3 is where you pick Flow A
or Flow B.**

## Prerequisites

- `az` CLI logged in to the tenant that owns your subscription (`az login`).
- `azd` logged in to the **same** tenant (`azd auth login`). If `az` and `azd`
  are on different accounts, `azd deploy` fails with a subscription-access error.
- A Foundry project with a model deployment, **in a region that supports Foundry
  Hosted Agents**. If the project's region isn't supported, `azd deploy` (step 5)
  fails with `400 … "Unsupported region for Foundry Hosted Agents"`. `eastus2` is a
  known-good region (validated); pick a supported region for the project you deploy
  the agent to.
- Permission to **create Entra app registrations**. For **Flow A** you also need
  rights to **grant admin consent**; for **Flow B** you only need to **own/edit App A**.

Set shared variables:

```bash
TENANT_ID="<your-tenant-guid>"
PROJECT_ENDPOINT="https://<account>.services.ai.azure.com/api/projects/<project>"
```

## Step 1 — App A (the MCP resource) with a delegated scope

```bash
# Create the app and capture its appId
APPA_ID=$(az ad app create --display-name "private-entra-mcp" \
  --sign-in-audience AzureADMyOrg --query appId -o tsv)

# Application ID URI — this becomes the token audience
az ad app update --id "$APPA_ID" --identifier-uris "api://$APPA_ID"
```

Add a delegated scope `Mcp.Access` and record its id (you need `SCOPE_ID` in
Step 3):

```bash
SCOPE_ID=$(python -c "import uuid;print(uuid.uuid4())")
az rest --method PATCH \
  --url "https://graph.microsoft.com/v1.0/applications(appId='$APPA_ID')" \
  --headers "Content-Type=application/json" \
  --body "{\"api\":{\"requestedAccessTokenVersion\":2,\"oauth2PermissionScopes\":[{\"id\":\"$SCOPE_ID\",\"adminConsentDescription\":\"Access the MCP on behalf of the user\",\"adminConsentDisplayName\":\"Access MCP\",\"userConsentDescription\":\"Access the MCP on your behalf\",\"userConsentDisplayName\":\"Access MCP\",\"value\":\"Mcp.Access\",\"type\":\"User\",\"isEnabled\":true}]}}"

# Service principal (needed so the scope resolves at token time)
az ad sp create --id "$APPA_ID"
```

> **`requestedAccessTokenVersion: 2`** makes App A issue v2.0 tokens (`aud` = the
> bare client-id GUID, issuer `.../v2.0`). The bundled MCP server accepts both v1
> and v2 forms, but mismatched issuer/audience is the #1 cause of a `401` from the
> MCP — see [Troubleshooting](#troubleshooting).

## Step 2 — App B (the OBO client)

```bash
APPB_ID=$(az ad app create --display-name "obo-agent-client" \
  --sign-in-audience AzureADMyOrg --query appId -o tsv)

# Client secret (capture stdout only — the WARNING goes to stderr)
APPB_SECRET=$(az ad app credential reset --id "$APPB_ID" \
  --display-name "obo-secret" --years 1 --query password -o tsv)

# Service principal
az ad sp create --id "$APPB_ID"

# Allow public-client (device-code) flow so you can mint a caller token in Step 6
az ad app update --id "$APPB_ID" --set isFallbackPublicClient=true

# Expose a scope so a caller can get a user token AUDIENCED TO App B
# (this is what the caller sends as x-client-authorization / the OBO assertion)
AAU_ID=$(python -c "import uuid;print(uuid.uuid4())")
az rest --method PATCH \
  --url "https://graph.microsoft.com/v1.0/applications(appId='$APPB_ID')" \
  --headers "Content-Type=application/json" \
  --body "{\"identifierUris\":[\"api://$APPB_ID\"],\"api\":{\"oauth2PermissionScopes\":[{\"id\":\"$AAU_ID\",\"adminConsentDescription\":\"Call the agent on behalf of the user\",\"adminConsentDisplayName\":\"Access as user\",\"userConsentDescription\":\"Act on your behalf\",\"userConsentDisplayName\":\"Access as user\",\"value\":\"access_as_user\",\"type\":\"User\",\"isEnabled\":true}]}}"
```

## Step 3 — Make the exchange consent-free (pick ONE flow)

This is **the only step that differs** between the two flows. Do **either** 3A **or**
3B — not both. (Both produce the identical runtime result: the OBO exchange in
Step 7 succeeds with no consent prompt.)

### Flow A — admin consent (needs a tenant admin)

Grant App B the delegated `Mcp.Access` on App A, then admin-consent it:

```bash
az ad app permission add --id "$APPB_ID" --api "$APPA_ID" \
  --api-permissions "${SCOPE_ID}=Scope"
az ad app permission admin-consent --id "$APPB_ID"
```

**Expect** — a tenant-wide grant now exists (`Mcp.Access` / `AllPrincipals`),
which is what makes runtime calls consent-free. Verify with:

```bash
APPB_SP=$(az ad sp show --id "$APPB_ID" --query id -o tsv)
az rest --method GET \
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/$APPB_SP/oauth2PermissionGrants" \
  --query "value[].{scope:scope, consentType:consentType}" -o table
```

See the captured output in
[test-result/validation-report.md](test-result/validation-report.md#4-consent-suppression--both-flows-verified).

### Flow B — preAuthorizedApplications (no tenant admin)

Instead of a grant on App B, have **App A pre-authorize App B** for the
`Mcp.Access` scope. This is done on App A (which you own) and needs **no admin
role**:

```bash
az rest --method PATCH \
  --url "https://graph.microsoft.com/v1.0/applications(appId='$APPA_ID')" \
  --headers "Content-Type=application/json" \
  --body "{\"api\":{\"preAuthorizedApplications\":[{\"appId\":\"$APPB_ID\",\"delegatedPermissionIds\":[\"$SCOPE_ID\"]}]}}"
```

**Expect** — App A now lists App B as pre-authorized for the `Mcp.Access` scope.
Verify with:

```bash
az rest --method GET \
  --url "https://graph.microsoft.com/v1.0/applications(appId='$APPA_ID')?\$select=api" \
  | python -c "import sys,json;d=json.load(sys.stdin);print(d['api']['preAuthorizedApplications'])"
```

See the captured output in
[test-result/validation-report.md](test-result/validation-report.md#4-consent-suppression--both-flows-verified).

> **Pre-authorization removes the consent *prompt*, not the user's own access.** The
> MCP still validates the **user's** OBO'd token; the user must independently have
> whatever access the MCP's tools require. Pre-auth only says "App B may ask for
> App A's `Mcp.Access` without a consent screen."
>
> **The PATCH replaces the whole `preAuthorizedApplications` array** — to add more
> clients later, include all of them in one PATCH.

## Step 4 — Deploy the private MCP

The MCP server lives in [`private-mcp/`](private-mcp/). Deploy it to Azure
Container Apps. Build the image and create the app:

```bash
cd private-mcp/src
RG="rg-private-mcp"
az group create -n "$RG" -l eastus2
ACR="<uniqueacrname>"
az acr create -n "$ACR" -g "$RG" --sku Basic --admin-enabled true
az acr build --registry "$ACR" --image "private-mcp:v1" --file Dockerfile . --no-logs

az containerapp env create -n "cae-private-mcp" -g "$RG" -l eastus2
az containerapp create --name "private-mcp" -g "$RG" --environment "cae-private-mcp" \
  --image "$ACR.azurecr.io/private-mcp:v1" \
  --registry-server "$ACR.azurecr.io" \
  --registry-username "$(az acr credential show -n $ACR --query username -o tsv)" \
  --registry-password "$(az acr credential show -n $ACR --query 'passwords[0].value' -o tsv)" \
  --target-port 8000 --ingress external --min-replicas 1 \
  --env-vars "MCP_TENANT_ID=$TENANT_ID" "MCP_AUDIENCE=api://$APPA_ID" \
             "MCP_REQUIRED_SCOPE=Mcp.Access" "MCP_PUBLIC_URL=https://placeholder"
```

Read the app's URL, set `MCP_PUBLIC_URL` to it, and restart:

```bash
FQDN=$(az containerapp show -n private-mcp -g "$RG" \
  --query "properties.configuration.ingress.fqdn" -o tsv)
az containerapp update -n private-mcp -g "$RG" \
  --set-env-vars "MCP_PUBLIC_URL=https://$FQDN"
MCP_URL="https://$FQDN/mcp"
```

**Expect** — the MCP rejects unauthenticated calls (`401`) and publishes its
protected-resource metadata (`200`). Verify with:

```bash
curl -s -o /dev/null -w "no-auth: %{http_code}\n" -X POST "$MCP_URL" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d '{}'
curl -s -o /dev/null -w "PRM: %{http_code}\n" "https://$FQDN/.well-known/oauth-protected-resource"
```

See the captured output in
[test-result/validation-report.md](test-result/validation-report.md#3-private-mcp-deploy--rejects-anonymous-publishes-metadata).

> `az containerapp` log streaming can crash on Windows with a `charmap`/cp1252
> `UnicodeEncodeError` — a console-rendering bug, not a deploy failure. Use
> `az acr build ... --no-logs` and check with `az containerapp show`.

## Step 5 — Deploy the agent

From the sample root, point an azd environment at your **existing** project and the
values above, then deploy. `azd` builds the image, pushes it, and wires ACR/RBAC.

```bash
azd env new sample19 --subscription "<sub-id>" --location eastus2
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<model-deployment>"
azd env set FOUNDRY_PROJECT_ENDPOINT      "$PROJECT_ENDPOINT"
azd env set AZURE_TENANT_ID   "$TENANT_ID"
azd env set OBO_TENANT_ID     "$TENANT_ID"
azd env set OBO_CLIENT_ID     "$APPB_ID"
azd env set OBO_CLIENT_SECRET "$APPB_SECRET"     # store as a secret in real deployments
azd env set MCP_SERVER_URL    "$MCP_URL"
azd env set MCP_TOKEN_SCOPE   "api://$APPA_ID/.default"

# Connect to your existing project. Write AZURE_AI_PROJECT_ID directly into
# .azure/sample19/.env — a leading "/" is mangled by Git Bash via `azd env set`.
#   AZURE_AI_PROJECT_ID="/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<acct>/projects/<proj>"

azd deploy
```

**Expect** — the agent version reaches `active` (`… Done` / `SUCCESS: Your
application was deployed …`). See the captured output in
[test-result/validation-report.md](test-result/validation-report.md#5-agent-deploy--reached-active).

## Step 6 — Get a caller (user) token for App B

The caller sends a token **audienced to App B** as `x-client-authorization`. Mint
one with an interactive device-code sign-in (App B allows public-client flows from
Step 2):

```python
import msal
app = msal.PublicClientApplication(
    "<APPB_ID>", authority="https://login.microsoftonline.com/<TENANT_ID>")
flow = app.initiate_device_flow(scopes=["api://<APPB_ID>/access_as_user"])
print(flow["message"])                       # open the URL, enter the code, sign in
result = app.acquire_token_by_device_flow(flow)
print(result["access_token"])                # this is the caller token
```

> Why not `az account get-access-token --resource api://<app-b>`? The `az` CLI's
> own client isn't consented to App B, so that returns `AADSTS65001`. Use the
> device-code flow above (or your app's normal sign-in), which requests the token
> *through App B*.

## Step 7 — Invoke end-to-end

```bash
CALLER_TOKEN="<the token from Step 6>"
ARM_TOKEN=$(az account get-access-token --resource https://ai.azure.com --query accessToken -o tsv)
AGENT="agent-framework-agent-with-direct-mcp-obo-exchange-responses"

curl -s -X POST \
  "$PROJECT_ENDPOINT/agents/$AGENT/endpoint/protocols/openai/responses?api-version=v1" \
  -H "Authorization: Bearer $ARM_TOKEN" \
  -H "x-client-authorization: Bearer $CALLER_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Foundry-Features: HostedAgents=V1Preview" \
  -d '{"input":"Call the whoami tool and tell me exactly what it returns.","stream":false}'
```

**Expect** — the MCP `whoami` reflects the OBO'd **user** (identical output whether
you used Flow A or Flow B):

```
The whoami tool returns: caller client_id=<App B appId>; scopes=Mcp.Access
```

That output proves the whole chain: the caller's user token was exchanged
On-Behalf-Of the user for a token scoped to App A (the MCP), the agent called the
MCP directly, and the MCP validated it and ran the tool as that user. See the
captured run in
[test-result/validation-report.md](test-result/validation-report.md#1-the-headline-result--mcp-ran-as-the-signed-in-user).

## Why two apps? {#why-two-apps}

OBO **structurally requires a confidential client** — the `client_id` in the token
exchange must be an app that (a) is permitted to call the resource on the user's
behalf, and (b) authenticates with a real credential (secret/certificate). That is
**App B**. The Foundry **agent identity cannot be that client** — it is a federated
(FMI) identity, and Entra forbids using a federated token as a credential for a
further federated exchange (`AADSTS700231`) and rejects the agent-identity type as
an OBO client subject (`AADSTS70070`). So a second app registration is unavoidable
for in-code OBO on a hosted agent. (The agent identity **can** call an Entra MCP
**as the agent itself** — but that is agent identity, not per-user OBO.)

## Troubleshooting {#troubleshooting}

| Symptom | Cause | Fix |
| --- | --- | --- |
| Agent: `No caller token found` | No `x-client-authorization` header sent | Send it via `curl` (`azd ai agent invoke` can't). No agent-identity fallback here — see [18-direct-mcp-obo](../18-direct-mcp-obo/) for that. |
| OBO `AADSTS65001` (consent required) | Step 3 not done, or wrong scope id | **Flow A:** re-run `az ad app permission admin-consent --id "$APPB_ID"`. **Flow B:** verify App A's `api.preAuthorizedApplications` lists App B with the correct `SCOPE_ID`. |
| Flow B: pre-auth "succeeded" but consent still prompts | PATCH replaced the array or used a stale scope id | GET App A's `api.preAuthorizedApplications` and confirm App B + the correct `SCOPE_ID` |
| OBO `AADSTS50013` / invalid assertion | The caller token's audience isn't App B | Mint the token *through App B* (device-code, Step 6), not for another resource |
| MCP `401` on a token that looks valid | issuer/audience mismatch (v1 vs v2 token) | Set App A `requestedAccessTokenVersion: 2`; the bundled MCP accepts both `api://<id>` and the bare GUID, and both issuers |
| MCP `403 insufficient_scope` | Downstream token lacks `Mcp.Access` | Confirm Step 3 approved the scope; OBO requests `api://<app-a>/.default` |
| `azd deploy` — `400 "Unsupported region for Foundry Hosted Agents"` | The Foundry project's region doesn't support hosted agents | Deploy the agent to a project in a supported region (e.g. `eastus2`, validated). The MCP/App A/App B can live anywhere. |
| `azd deploy` — subscription access error | `az` and `azd` on different tenants/accounts | `azd auth login --tenant-id <tenant>` as the subscription owner |
| `azd env set` mangles a `/`-leading value | Git Bash path conversion | Write `AZURE_AI_PROJECT_ID` directly into `.azure/<env>/.env` |
