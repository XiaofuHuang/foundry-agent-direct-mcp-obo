# Agent with Direct MCP + Entra OBO exchange (Responses Protocol)

A Foundry **hosted agent** that calls a tool server **as the person using it** —
and that person is **never shown an "allow access?" popup**.

## What this sample does (in plain words)

Your agent needs to call a **tool server** (an **MCP** server — think "a web API
full of tools the model can call"). You want each tool call to run **as the user
who's chatting with the agent**, not as some shared robot account — so the tool
server can enforce *that user's* permissions.

Normally, making a tool act "as the user" means the user gets an interactive
**consent prompt** the first time ("Agent X wants to access Y — Allow?"). This
sample removes that prompt. An admin (or the tool owner) approves the access
**once, up front**; after that, every user just works, no popup.

The trick is a standard identity pattern called **On-Behalf-Of (OBO)**: the agent
takes the user's sign-in token and quietly swaps it for a token that the tool
server accepts — *still representing the same user*. All of that happens in the
agent's code; the user sees nothing.

> **The one-line proof this works:** you call the agent, it calls the MCP's
> `whoami` tool, and `whoami` reports **your** identity back — not the agent's.

## How it's different from a "normal" custom MCP connection

| | Typical custom-MCP connection | **This sample (OBO)** |
|---|---|---|
| Who the tool sees | the user | the user |
| First-time user experience | **interactive consent popup** per user | **no popup** — approved once, up front |
| Who approves access | each end user, at call time | an admin / tool owner, at setup time |

So: **use this sample when you want per-user identity at the tool *without* making
every user click through a consent screen.**

> **Prefer [Foundry Toolbox](../04-foundry-toolbox/) for most cases** — it attaches
> tools and handles auth for you. Reach for this sample only when you specifically
> need a **direct** MCP connection your own code controls.

## The idea in 4 steps

```mermaid
flowchart LR
    Caller([User])
    subgraph Foundry["Foundry hosted agent"]
      Agent["Agent code<br/>does the OBO swap"]
    end
    Entra[["Microsoft Entra ID<br/>(the identity service)"]]
    MCP[["MCP tool server<br/>(trusts Entra tokens)"]]

    Caller -->|"1 calls agent, passes their sign-in token"| Agent
    Agent -->|"2 swaps token On-Behalf-Of the user"| Entra
    Entra -->|"gives back a token for the MCP, still the user"| Agent
    Agent -->|"3 calls the MCP with that token"| MCP
    MCP -->|"4 validates it, runs the tool AS THE USER"| Agent
```

1. The user calls the agent and passes their sign-in token (in a header —
   `x-client-authorization`; see the note below on why a header is needed).
2. The agent's code exchanges that token **On-Behalf-Of** the user for a new token
   scoped to the MCP.
3. The agent calls the MCP directly with the new token.
4. The MCP validates it and runs the tool as that user. No consent prompt, because
   access was approved once at setup.

## Mini-glossary (if these terms are new)

| Term | In one line |
|---|---|
| **MCP server** | A tool server the model can call. Here it's Entra-protected — it only accepts valid Microsoft Entra tokens. |
| **OBO (On-Behalf-Of)** | An OAuth2 exchange: swap "a token for me" into "a token for a *different* service, still as me." |
| **App A** | The identity of the **MCP** (what tokens are checked against). It "exposes a scope" named `Mcp.Access`. |
| **App B** | The **client** the agent logs in as to perform the swap. It has a **secret**. OBO structurally requires this — the agent's own identity can't do the swap ([why](test-result/custom-mcp-as-user-agent-code-vs-platform.md)). |
| **Scope / audience** | A token is minted *for* an audience (a specific app) with certain scopes (permissions). The MCP only accepts tokens whose audience is App A. |

## What you set up once

Three things, all with copy-paste commands in **[SETUP.md](SETUP.md)**:

1. **App A** — the MCP's identity, exposing a `Mcp.Access` scope.
2. **App B** — the client the agent uses for the swap (has a **secret**).
3. **The private MCP server** — deploy [`private-mcp/`](private-mcp/) to Azure; it
   validates Entra tokens whose audience is App A.

Then you approve App B → App A **once** (this is what kills the consent popup),
deploy the agent, and invoke it.

### Two ways to approve it once (pick the one you have rights for)

The "approve once" step can be done two equivalent ways — **the only difference
between them** — and both give identical runtime behavior (no popup):

| | **Flow A — admin consent** | **Flow B — pre-authorize** |
|---|---|---|
| Configured on | App B (the client) | App A (the resource) |
| Who can do it | a **tenant admin** | **App A's owner** |
| Needs tenant-admin role? | **Yes** | **No** |
| Use when | you don't own App A / want a tenant-wide grant | you own the MCP app but aren't an admin |

[SETUP.md](SETUP.md) step 3 has the exact commands for each.

## How to try it

The full, validated walkthrough — create App A, create App B, approve consent,
deploy the MCP, deploy the agent, mint a test user token, and invoke end-to-end —
is in **[SETUP.md](SETUP.md)**. It was run against a live tenant; the captured
output is in [test-result/validation-report.md](test-result/validation-report.md).

> **Region:** deploy the agent to a Foundry project in a region that supports
> **Foundry Hosted Agents** (`eastus2` is validated). An unsupported region makes
> `azd deploy` fail with `"Unsupported region for Foundry Hosted Agents"`. The MCP,
> App A, and App B can live anywhere.

The agent reads these environment variables (`.env` locally, or `azd env set` for
deploy):

```
FOUNDRY_PROJECT_ENDPOINT="https://<account>.services.ai.azure.com/api/projects/<project>"
AZURE_AI_MODEL_DEPLOYMENT_NAME="<your model deployment>"

# App B — the OBO client (the swap is done as this app)
OBO_TENANT_ID="<tenant-guid>"
OBO_CLIENT_ID="<app-b-client-id>"
OBO_CLIENT_SECRET="<app-b-secret>"        # store as a secret in real deployments

# The private MCP + the audience to swap the user token FOR (App A)
MCP_SERVER_URL="https://<your-mcp>.<region>.azurecontainerapps.io/mcp"
MCP_TOKEN_SCOPE="api://<app-a-id>/.default"
```

## Why the user's token arrives in a header (`x-client-authorization`)

A Foundry hosted agent's container **never receives the caller's normal
`Authorization` token** — the platform gateway validates and strips it for
security. The only caller-controlled channel that survives the gateway is the
`x-client-*` family of headers. So to act as the user, the user's token is passed
in **`x-client-authorization`**, which your code reads and exchanges. There is
**no agent-identity fallback** here — a request without that header fails with a
clear error (that's the whole point of this sample; for the fallback/pass-through
variants use [18-direct-mcp-obo](../18-direct-mcp-obo/)).

This is implemented in
[main.py](src/agent-framework-agent-with-direct-mcp-obo-exchange-responses/main.py)
+ [obo.py](src/agent-framework-agent-with-direct-mcp-obo-exchange-responses/obo.py):
a custom `httpx.Auth` runs the OBO swap on **every** outbound MCP request (the
connection handshake *and* each tool call).

## Session isolation (a separate, independent feature)

Keeping each user's *sessions / conversations / `$HOME`* private is handled by the
**platform**, not this sample's code, and composes with OBO. To scope sessions for
your own app's end users, a trusted middle-tier sends
`x-ms-user-identity: <stable-user-id>` (needs the `UserIdentityImpersonation` RBAC
permission on the agent) — send it **alongside** `x-client-authorization`. See
[Isolate hosted agent sessions per user](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/isolate-sessions-per-user).

## Files & further reading

- [SETUP.md](SETUP.md) — the step-by-step commands (App A, App B, consent, deploy, invoke).
- [private-mcp/](private-mcp/) — the downstream Entra-protected MCP server + its deploy.
- [src/…/main.py](src/agent-framework-agent-with-direct-mcp-obo-exchange-responses/main.py) — the host bridge + the OBO `httpx.Auth`.
- [src/…/obo.py](src/agent-framework-agent-with-direct-mcp-obo-exchange-responses/obo.py) — the `OnBehalfOfCredential` exchange.
- [test-result/](test-result/) — the live validation report **plus** deep-dive analysis:
  - [validation-report.md](test-result/validation-report.md) — captured end-to-end output + the full approach matrix.
  - [custom-mcp-as-user-agent-code-vs-platform.md](test-result/custom-mcp-as-user-agent-code-vs-platform.md) — why per-user impersonation to a custom MCP is server-side on Foundry today.
  - [obo-mcp-flow-non-foundry.md](test-result/obo-mcp-flow-non-foundry.md) — the standard OBO flow when the agent is **not** in Foundry.

## Related samples

- [18-direct-mcp-obo](../18-direct-mcp-obo/) — sibling: agent identity or verbatim caller-token pass-through (no exchange).
- [04-foundry-toolbox](../04-foundry-toolbox/) — the preferred, managed way to attach MCP tools (handles auth for you).
- [03-mcp](../03-mcp/) — service-side MCP with `get_mcp_tool`.
- [Deploy a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/deploy-hosted-agent)
