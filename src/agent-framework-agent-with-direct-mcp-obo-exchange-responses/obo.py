# Copyright (c) Microsoft. All rights reserved.

"""Microsoft Entra On-Behalf-Of (OBO) token exchange for a direct MCP connection.

This isolates the one job that makes sample 19 different from sample 18: given a
caller's Entra user token (the *assertion*), mint a **downstream-scoped** token
that represents the same user against a *different* resource — the MCP server.

The exchange is a standard OAuth2 On-Behalf-Of grant. ``OnBehalfOfCredential``
(from ``azure.identity``) wraps MSAL's ``acquire_token_on_behalf_of``: it
authenticates as a confidential client (app id + secret) and swaps the incoming
user assertion for a token whose audience is the requested scope, preserving the
user's identity and consent.

Configuration comes from three environment variables that describe the
confidential client registered for the exchange:

- ``OBO_TENANT_ID`` — the Entra tenant the app is registered in.
- ``OBO_CLIENT_ID`` — the confidential client's application (client) id.
- ``OBO_CLIENT_SECRET`` — a client secret for that app.

The app must have been granted delegated permission to the downstream MCP
resource (with admin consent) for the exchange to succeed.
"""

from __future__ import annotations

import os

from azure.identity import OnBehalfOfCredential


class OboConfigError(RuntimeError):
    """Raised when the confidential-client configuration is incomplete."""


def build_obo_credential(user_assertion: str) -> OnBehalfOfCredential:
    """Build an ``OnBehalfOfCredential`` for *user_assertion*.

    The returned credential mints downstream tokens on behalf of the user the
    assertion represents. Call ``.get_token(scope)`` on it to perform the actual
    exchange; the credential caches and refreshes tokens internally, so it is
    cheap to call per request.

    :param user_assertion: The caller's Entra access token (a bearer token,
        without the ``Bearer `` prefix) to use as the OBO assertion.
    :raises OboConfigError: if any of ``OBO_TENANT_ID`` / ``OBO_CLIENT_ID`` /
        ``OBO_CLIENT_SECRET`` is missing.
    """
    tenant_id = os.environ.get("OBO_TENANT_ID")
    client_id = os.environ.get("OBO_CLIENT_ID")
    client_secret = os.environ.get("OBO_CLIENT_SECRET")

    missing = [
        name
        for name, value in (
            ("OBO_TENANT_ID", tenant_id),
            ("OBO_CLIENT_ID", client_id),
            ("OBO_CLIENT_SECRET", client_secret),
        )
        if not value
    ]
    if missing:
        raise OboConfigError(
            "On-Behalf-Of exchange is not configured. Missing environment "
            f"variable(s): {', '.join(missing)}. Register a confidential client "
            "and set OBO_TENANT_ID, OBO_CLIENT_ID, and OBO_CLIENT_SECRET."
        )

    return OnBehalfOfCredential(
        tenant_id=tenant_id,
        client_id=client_id,
        client_secret=client_secret,
        user_assertion=user_assertion,
    )
