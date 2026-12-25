"""Seed an OAuth client from the machine that runs the gateway.

Why this is a local command and not an HTTP route
-------------------------------------------------
Registering a client normally needs a `rag:admin` token, but in `auth_mode=oauth`
there is no token until a client exists: the authorization flow needs a
`client_id`, and the flow is how tokens are minted. That is a closed loop.

The loop can be opened over HTTP (accept the admin password on the route until
a client exists) or locally. Locally is the better trade:

* the gateway's bearer middleware has no unauthenticated hole to punch, so the
  network surface stays "every `/v1` request needs a token, always";
* the person running it already has the filesystem the OAuth store lives on, so
  the attack this prevents — a remote caller guessing a password — is not the
  threat model for a file they can already read;
* an HTTP door that "stops working once a client exists" is still a door on the
  first boot of every new deployment, before anyone has set a password.

The cost is that seeding needs shell access to the container, which is the same
access needed to start it.
"""
from __future__ import annotations

import argparse
import sys

from rag_store.gateway.store import OAuthStore
from rag_store.sdk.auth import ALL_SCOPES
from rag_store.sdk.settings import Settings, load_settings


def seed(store: OAuthStore, *, client_id: str, redirect_uris: list[str],
         scopes: list[str], client_name: str = "") -> bool:
    """Write one client. Returns False when it already existed.

    Scopes are validated here for the same reason the REST route validates them:
    a typo must not silently become a permission the consent page will honour.
    """
    from mcp.shared.auth import OAuthClientInformationFull
    from pydantic import AnyUrl, ValidationError

    unknown = [scope for scope in scopes if scope not in ALL_SCOPES]
    if unknown:
        raise ValueError(f"unknown scopes: {', '.join(unknown)}; "
                         f"allowed: {', '.join(ALL_SCOPES)}")
    if not redirect_uris:
        raise ValueError("at least one redirect_uri is required")

    try:
        client = OAuthClientInformationFull(
            client_id=client_id,
            client_name=client_name or None,
            redirect_uris=[AnyUrl(uri) for uri in redirect_uris],
            scope=" ".join(scopes),
            # A public client: it holds no secret, and PKCE is what binds the
            # code to the caller. Leaving this unset makes the token endpoint
            # reject the exchange with "Unsupported auth method: None", which
            # reads as "you are not authenticated" rather than "the client was
            # misconfigured".
            token_endpoint_auth_method="none")
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc

    existed = store.get_client(client_id) is not None
    store.put_client(client)
    return not existed


def main(argv: list[str] | None = None, *, settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rag-store-seed-client",
        description="Register an OAuth client in the gateway's local store. "
                    "Run this on the machine that runs the gateway; it writes "
                    "the SQLite file directly and makes no HTTP request.")
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--redirect-uri", action="append", default=[],
                        help="Repeatable. Must match what the client sends.")
    parser.add_argument("--scope", action="append", default=[],
                        help=f"Repeatable; one of {', '.join(ALL_SCOPES)}. "
                             "This is the ceiling the client may request.")
    parser.add_argument("--name", default="")
    args = parser.parse_args(argv)

    # Imported here, not at module scope: the entry point is also imported by
    # tests that should not need the gateway's assembly module.
    from rag_store.gateway.main import oauth_database

    settings = settings or load_settings()
    if settings.auth_mode != "oauth":
        print(f"RAG_STORE_AUTH_MODE={settings.auth_mode!r}: clients only exist in "
              "oauth mode; nothing was written.", file=sys.stderr)
        return 2

    # `settings.database(...)`, not the raw path: with RAG_STORE_DATABASE_URL
    # set the gateway reads clients from PostgreSQL, so writing the SQLite file
    # seeded a client the token endpoint would never see.
    store = OAuthStore(settings.database(oauth_database(settings)))
    try:
        created = seed(store, client_id=args.client_id,
                       redirect_uris=args.redirect_uri,
                       scopes=args.scope or ["rag:read"], client_name=args.name)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"{'registered' if created else 'updated'} client {args.client_id!r} "
          f"in {store.database}")
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    raise SystemExit(main())
