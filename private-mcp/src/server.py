# Copyright (c) Microsoft. All rights reserved.

"""A minimal private MCP server that authenticates callers with Microsoft Entra.

This is the *downstream* half of the OBO story in ``19-direct-mcp-obo-exchange``.
The hosted agent exchanges the caller's token On-Behalf-Of the user for a token
scoped to this server, then calls it directly (no toolbox). This server validates
that Entra token and runs tools **as the user** -- so there is no interactive,
per-call MCP consent: consent was granted once, up front, when an admin consented
to the agent's delegated permission to this API.

It is a **pure resource server**: it only *verifies* bearer tokens (issuer,
audience, signature via the tenant's JWKS). It does not implement any OAuth
authorization/registration/token endpoints -- Microsoft Entra is the authority.

Built on the Model Context Protocol Python SDK (``mcp``): ``FastMCP`` with a
custom ``TokenVerifier`` wired in as ``auth`` + ``token_verifier``, served over
streamable HTTP at ``/mcp``.

Configuration (environment variables):

- ``MCP_TENANT_ID``  -- the Entra tenant that issues and validates tokens.
- ``MCP_AUDIENCE``   -- the audience this server requires, i.e. the API app's
  Application ID URI (e.g. ``api://<mcp-app-id>``). Must match what the agent
  exchanges its token *for* (the agent sets ``MCP_TOKEN_SCOPE=<audience>/.default``).
- ``MCP_PUBLIC_URL`` -- this server's public URL (the resource identifier;
  also enables the ``/.well-known/oauth-protected-resource`` metadata route).
- ``MCP_REQUIRED_SCOPE`` -- optional. If set, the delegated scope a caller's
  token must carry (e.g. ``Mcp.Access``); enforced by the SDK middleware.
- ``PORT`` -- optional. Port to listen on (default ``8000``).
"""

from __future__ import annotations

import os

import anyio
import jwt
from dotenv import load_dotenv
from jwt import PyJWKClient
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP

load_dotenv()

TENANT_ID = os.environ["MCP_TENANT_ID"]
AUDIENCE = os.environ["MCP_AUDIENCE"]
PUBLIC_URL = os.environ["MCP_PUBLIC_URL"]
REQUIRED_SCOPE = os.environ.get("MCP_REQUIRED_SCOPE") or None
PORT = int(os.environ.get("PORT", "8000"))

# Accept both audience forms. Depending on the API app's
# ``requestedAccessTokenVersion``, Entra puts either the Application ID URI
# (``api://<app-id>``, v1) or the bare client-id GUID (v2) in the ``aud`` claim.
# Accepting both means the server works regardless of that setting.
_bare = AUDIENCE.removeprefix("api://")
VALID_AUDIENCES = [AUDIENCE, _bare, f"api://{_bare}"]

# Accept both the v2.0 issuer and the v1.0 (sts.windows.net) issuer, since an
# OBO exchange can return either token version.
VALID_ISSUERS = [
    f"https://login.microsoftonline.com/{TENANT_ID}/v2.0",
    f"https://sts.windows.net/{TENANT_ID}/",
]
ISSUER = VALID_ISSUERS[0]
JWKS_URL = f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys"


class EntraTokenVerifier(TokenVerifier):
    """Validates a Microsoft Entra JWT (issuer, audience, RS256 signature).

    Implements the MCP SDK ``TokenVerifier`` protocol: ``verify_token`` returns an
    ``AccessToken`` when the token is valid and ``None`` otherwise -- it must never
    raise, because the bearer-auth middleware only checks truthiness.
    """

    def __init__(self) -> None:
        # PyJWKClient caches signing keys, so repeated lookups are cheap.
        self._jwks = PyJWKClient(JWKS_URL)

    def _decode(self, token: str) -> dict:
        signing_key = self._jwks.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=VALID_AUDIENCES,
            issuer=VALID_ISSUERS,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            # get_signing_key_from_jwt performs blocking network I/O on a cache
            # miss; offload it so we don't stall the event loop.
            claims = await anyio.to_thread.run_sync(self._decode, token)
        except Exception:  # noqa: BLE001 -- any validation failure means "unauthenticated"
            return None

        # Delegated (user) tokens carry space-delimited scopes in "scp";
        # app-only tokens carry roles in "roles". Prefer scp for the OBO case.
        scp = claims.get("scp")
        scopes = scp.split() if isinstance(scp, str) else list(claims.get("roles", []))

        return AccessToken(
            token=token,
            client_id=claims.get("appid") or claims.get("azp") or claims.get("sub", ""),
            scopes=scopes,
            expires_at=claims.get("exp"),
        )


mcp = FastMCP(
    name="private-entra-mcp",
    host="0.0.0.0",
    port=PORT,
    token_verifier=EntraTokenVerifier(),
    auth=AuthSettings(
        issuer_url=ISSUER,
        resource_server_url=PUBLIC_URL,
        required_scopes=[REQUIRED_SCOPE] if REQUIRED_SCOPE else None,
    ),
)


@mcp.tool()
def whoami() -> str:
    """Return the identity of the caller as seen from the validated Entra token.

    With the OBO flow, this is the *end user* the agent acted on behalf of --
    demonstrating that the user's identity, not the agent's, reached the tool.
    """
    token = get_access_token()
    if token is None:
        return "anonymous"
    scopes = ", ".join(token.scopes) if token.scopes else "(none)"
    return f"caller client_id={token.client_id}; scopes={scopes}"


@mcp.tool()
def echo(text: str) -> str:
    """Echo back the provided text. A trivial tool for connectivity checks."""
    return text


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
