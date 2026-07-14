# Copyright (c) Microsoft. All rights reserved.

"""Direct MCP connection with a real Entra On-Behalf-Of exchange -- no toolbox.

This hosted agent connects **directly** to a remote MCP server from inside the
container and authenticates each request with a token it mints itself via a
Microsoft Entra **On-Behalf-Of (OBO)** exchange. It is the OBO-exchange
counterpart to the sibling sample ``18-direct-mcp-obo``; the only thing that
differs is where the downstream token comes from:

- ``18-direct-mcp-obo`` either uses the **agent/developer identity**
  (``DefaultAzureCredential``) or forwards the caller's token **verbatim**
  (pass-through). It works when the caller already holds a token whose audience
  is the MCP server.
- **This sample** takes the caller's Entra user token and performs a genuine OBO
  **exchange** (confidential client + secret) to obtain a *different*,
  downstream-scoped token for the MCP server. This is the common real-world
  case: the caller authenticates to *the agent's* API, and the agent must then
  get a token for a *separate* downstream resource while still acting as the
  user.

Flow per request:

1. The caller sends ``x-client-authorization: Bearer <user_token>`` on the
   invoke request. Foundry forwards every ``x-client-*`` request header to the
   container and exposes them via ``ResponseContext.client_headers`` (lowercased).
2. ``OboExchangeResponsesHostServer`` copies those headers into a request-scoped
   ContextVar for the lifetime of the response stream.
3. On **every** outbound MCP request (the ``initialize``/``tools/list``
   handshake and each tool call), ``_OboMcpAuth`` reads the caller token, runs
   the OBO exchange for ``MCP_TOKEN_SCOPE``, and sets the ``Authorization``
   header to the downstream token.

There is **no** agent-identity fallback: this sample is specifically the OBO
story, so a request without a caller token fails with a clear error. For the
agent-identity or pass-through patterns, use ``18-direct-mcp-obo`` instead.

Per-user session isolation (keeping each user's sessions, conversations, and
``$HOME`` private) is a separate, platform-handled concern that composes with
this OBO exchange -- a caller can send both ``x-ms-user-identity`` (to scope the
session) and ``x-client-authorization`` (for the MCP exchange) on one request.
The platform does the scoping upstream, so no code here changes for it; see the
README's "Per-user session isolation" section.

Note: ``azd ai agent invoke`` has no ``--header`` flag, so a caller must send the
``x-client-authorization`` header with ``curl`` or an HTTP client (see README).
"""

import asyncio
import contextvars
import logging
import os
from collections.abc import AsyncIterable
from typing import Any, Generator

import httpx
from agent_framework import Agent, MCPStreamableHTTPTool
from agent_framework.foundry import FoundryChatClient
from agent_framework_foundry_hosting import ResponsesHostServer
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

from obo import build_obo_credential

# Load environment variables from .env file
load_dotenv()

logger = logging.getLogger(__name__)

# MCP server to connect to directly. Defaults to the Foundry MCP server, which
# authenticates with Entra ID and only requires the acting user to have access to
# the Foundry project.
MCP_SERVER_URL = os.environ.get("MCP_SERVER_URL", "https://mcp.ai.azure.com")
# Entra scope to exchange the caller's token FOR -- the downstream audience the
# MCP server validates. For the Foundry MCP server the audience is the server
# URL, so the scope is "<url>/.default".
MCP_TOKEN_SCOPE = os.environ.get("MCP_TOKEN_SCOPE", "https://mcp.ai.azure.com/.default")

# Inbound client header the caller sets to supply the OBO assertion:
#   x-client-authorization: Bearer <user_token>
CALLER_AUTH_HEADER = "x-client-authorization"

# Request-scoped copy of the inbound client headers, so the MCP auth flow (which
# runs deep inside the tool's HTTP client) can read the caller-supplied token
# without threading it through every call.
_caller_headers: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "obo_exchange_caller_headers", default={}
)


class MissingCallerTokenError(httpx.HTTPError):
    """Raised on an outbound MCP request when no caller token is available.

    This sample requires a caller-supplied Entra token to exchange; unlike
    ``18-direct-mcp-obo`` there is no agent-identity fallback.
    """


def _strip_bearer(value: str) -> str:
    """Return the raw token from an ``Authorization`` header value."""
    return value[7:] if value.lower().startswith("bearer ") else value


class _OboMcpAuth(httpx.Auth):
    """Per-request Entra OBO auth for a direct MCP connection.

    ``auth_flow`` runs on *every* outbound request -- the MCP ``initialize`` and
    ``tools/list`` handshake as well as each tool call -- so both connection and
    invocation are authenticated as the caller. It reads the caller's token from
    the request-scoped ContextVar, exchanges it for a downstream-scoped token via
    the On-Behalf-Of flow, and sets the ``Authorization`` header.
    """

    def __init__(self, scope: str) -> None:
        self._scope = scope

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        caller_token = _caller_headers.get({}).get(CALLER_AUTH_HEADER)
        if not caller_token:
            raise MissingCallerTokenError(
                f"No caller token found. Send the '{CALLER_AUTH_HEADER}' header "
                "with the invoke request so the agent can exchange it On-Behalf-Of "
                "the user. This sample has no agent-identity fallback; use "
                "18-direct-mcp-obo for that."
            )

        # OnBehalfOfCredential caches and refreshes internally, so building it and
        # calling get_token per request is cheap.
        credential = build_obo_credential(_strip_bearer(caller_token))
        downstream_token = credential.get_token(self._scope).token
        request.headers["Authorization"] = f"Bearer {downstream_token}"
        yield request


class OboExchangeResponsesHostServer(ResponsesHostServer):
    """Bridges inbound ``x-client-*`` headers into a request-scoped ContextVar.

    The Responses endpoint extracts every ``x-client-*`` header into
    ``ResponseContext.client_headers``, but a tool's HTTP auth flow can't reach
    that object. This override copies them into ``_caller_headers`` for the
    lifetime of the response stream so the OBO auth flow can read the caller
    token. It preserves the base contract (an ``async`` method returning an
    ``AsyncIterable``) by wrapping the inner stream in an async generator that
    sets and resets the ContextVar around iteration -- so it never touches the
    private streaming/conversion helpers.

    Per-user session isolation is orthogonal to the OBO exchange and is handled
    by the **platform**, not this code: Foundry scopes each caller's sessions,
    conversations, and ``$HOME`` from their Entra identity (or a delegated
    ``x-ms-user-identity`` header) *before* the request reaches the container, so
    there is nothing to wire up here for isolation to work (see README). What the
    platform *does* surface to container code is the resulting partition keys on
    ``context.isolation`` -- read-only ``user_key`` / ``chat_key`` you can use to
    key your own external storage. This override just logs them to make the
    partitioning observable; it doesn't drive any behavior.
    """

    async def _handle_response(
        self,
        request: Any,
        context: Any,
        cancellation_signal: asyncio.Event,
    ) -> AsyncIterable[Any]:
        isolation = getattr(context, "isolation", None)
        if isolation is not None:
            logger.info(
                "Request isolation: user_key=%s chat_key=%s",
                isolation.user_key,
                isolation.chat_key,
            )

        inner = await super()._handle_response(request, context, cancellation_signal)
        client_headers = dict(getattr(context, "client_headers", {}) or {})

        async def _scoped() -> AsyncIterable[Any]:
            token = _caller_headers.set(client_headers)
            try:
                async for event in inner:
                    yield event
            finally:
                _caller_headers.reset(token)

        return _scoped()


async def main():
    # DefaultAzureCredential is used only for the FoundryChatClient (talking to
    # the model). The MCP connection is authenticated separately, per request, via
    # the On-Behalf-Of exchange in _OboMcpAuth.
    credential = DefaultAzureCredential()

    # Direct, container-side MCP tool. The custom httpx client authenticates every
    # request (handshake + tool calls) via _OboMcpAuth. No toolbox, no
    # service-side get_mcp_tool -- the downstream token is exchanged here.
    http_client = httpx.AsyncClient(
        auth=_OboMcpAuth(MCP_TOKEN_SCOPE),
        timeout=120.0,
        follow_redirects=True,
    )
    mcp_tool = MCPStreamableHTTPTool(
        name="direct_mcp",
        url=MCP_SERVER_URL,
        http_client=http_client,
        approval_mode="never_require",
    )

    client = FoundryChatClient(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
        credential=credential,
    )

    agent = Agent(
        client=client,
        instructions="You are a friendly assistant. Keep your answers brief.",
        tools=mcp_tool,
        # History is managed by the hosting infrastructure, so the service does
        # not need to store it. https://developers.openai.com/api/reference/responses/methods/create
        default_options={"store": False},
    )

    server = OboExchangeResponsesHostServer(agent)
    await server.run_async()


if __name__ == "__main__":
    asyncio.run(main())
