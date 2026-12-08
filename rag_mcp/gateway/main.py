"""The gateway's Starlette application: one origin, two MCP mounts, one issuer.

```
/mcp/vector   → vector MCP service (Milvus)
/mcp/object   → object MCP service (MinIO)
/authorize/consent, /oauth/*, /.well-known/*  → OAuth 2.1 authorization server
/healthz, /metrics                            → operations
```

Every MCP request passes the shared auth middleware, so a token is validated the
same way whichever service it addresses; routing is path-based and the two
services share one issuer, which is what lets a single token reach both.

Auth modes (`MCP_AUTH_MODE`):

* `dev` — a static token from `MCP_DEV_TOKEN` is accepted. Loopback only.
* `oauth` — RFC 8414/9728 metadata, authorization-code + PKCE, and the local
  consent page. Loopback only: the consent password is a form field, and there
  is no TLS here.
"""
from __future__ import annotations

import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from rag_mcp.gateway.consent import consent_endpoint
from rag_mcp.gateway.oauth_provider import SimpleOAuthProvider
from rag_mcp.gateway.store import OAuthStore
from rag_mcp.sdk import metrics
from rag_mcp.sdk.auth import ALL_SCOPES
from mcp.server.auth.provider import ProviderTokenVerifier

from rag_mcp.sdk.settings import McpSettings, load_settings

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def oauth_database(settings: McpSettings) -> Path:
    """The gateway keeps its tokens beside the audit trail, not in the ledger."""
    return settings.audit_database.with_name("mcp_oauth.sqlite3")


def _require_loopback(settings: McpSettings) -> None:
    if settings.gateway_host not in LOOPBACK_HOSTS:
        raise RuntimeError(
            f"MCP_GATEWAY_HOST={settings.gateway_host!r} is not a loopback address. "
            "The gateway serves bearer tokens and an unencrypted consent form, so "
            "it must not be exposed on a network interface; put a TLS-terminating "
            "reverse proxy in front if remote access is needed.")


def _health(settings: McpSettings):
    async def endpoint(_request):
        return JSONResponse({
            "status": "ok",
            "service": "mcp-gateway",
            "version": settings.service_version,
            "auth_mode": settings.auth_mode,
            "mounts": ["/mcp/vector", "/mcp/object"],
            "rest": settings.rest_base_url if settings.rest_enabled else None,
            "issuer": settings.base_url,
        })
    return endpoint


def _metrics(_request):
    return Response(metrics.render(), media_type=metrics.CONTENT_TYPE)


class _RestAuthMiddleware:
    """Authenticate `/v1` requests with the same bearer token the MCP mounts use.

    The MCP sub-apps get their auth from the SDK's bearer middleware inside
    their own Starlette app. The REST routes live on the gateway app itself, so
    they need the equivalent here — otherwise `/v1` would either be open or
    reject every caller, depending on which side of the mount you look.

    It sets `scope["user"]` / `scope["auth"]` exactly as Starlette's
    `AuthenticationMiddleware` would, so `rag_mcp.rest` reads the caller the same
    way in both auth modes.
    """

    PREFIX = "/v1"

    def __init__(self, app, verifier, *, resource_metadata_url: str | None = None):
        self.app = app
        self.verifier = verifier
        self.resource_metadata_url = resource_metadata_url

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(self.PREFIX):
            await self.app(scope, receive, send)
            return

        from starlette.authentication import AuthCredentials
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

        header = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                header = value.decode("latin-1")
                break
        token = header[7:].strip() if header and header.lower().startswith("bearer ") else ""
        access = await self.verifier.verify_token(token) if token else None
        if access is None:
            await self._unauthorized(scope, receive, send)
            return

        user = AuthenticatedUser(access)
        scope = dict(scope, user=user, auth=AuthCredentials(access.scopes))
        await self.app(scope, receive, send)

    async def _unauthorized(self, scope, receive, send):
        import json

        from rag_mcp.sdk import metrics

        metrics.AUTH_FAILURES.labels(reason="invalid_token").inc()
        metadata = (f', resource_metadata="{self.resource_metadata_url}"'
                    if self.resource_metadata_url else "")
        body = json.dumps({"error": "invalid_token",
                           "error_description": "Authentication required"}).encode()
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()),
                                (b"www-authenticate",
                                 f"Bearer error=\"invalid_token\"{metadata}".encode())]})
        await send({"type": "http.response.body", "body": body})


class _MountSlashMiddleware:
    """Accept `/mcp/vector` as well as `/mcp/vector/`.

    Starlette's `Mount` only matches the slash-suffixed path and otherwise
    answers 307. Redirecting is correct for browsers but wrong for MCP clients,
    which POST a JSON-RPC body and do not follow redirects — the request would
    be lost. Rewriting the path in place keeps one canonical route for both.
    """

    MOUNTS = ("/mcp/vector", "/mcp/object")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] in self.MOUNTS:
            scope = dict(scope, path=scope["path"] + "/", raw_path=None)
        await self.app(scope, receive, send)


def build_app(settings: McpSettings | None = None) -> Starlette:
    """Assemble the gateway. Raises `RuntimeError` on an unsafe bind address."""
    settings = settings or load_settings()
    _require_loopback(settings)
    oauth_mode = settings.auth_mode.lower() == "oauth"

    from rag_mcp.object.server import build_server as build_object_server
    from rag_mcp.vector.server import build_server as build_vector_server

    # Imported late so `dev` mode does not require the auth route providers.
    if oauth_mode:
        from mcp.server.auth.routes import (create_auth_routes,
                                            create_protected_resource_routes)
        from mcp.server.auth.settings import (ClientRegistrationOptions,
                                              RevocationOptions)

        provider = SimpleOAuthProvider(
            OAuthStore(oauth_database(settings)),
            admin_password=settings.admin_password,
            access_ttl=settings.access_token_ttl,
            refresh_ttl=settings.refresh_token_ttl)
        from pydantic import AnyHttpUrl

        issuer = AnyHttpUrl(settings.base_url)
        auth_routes = create_auth_routes(
            provider, issuer,
            client_registration_options=ClientRegistrationOptions(
                enabled=False,  # the operator seeds clients; no open registration
                valid_scopes=list(ALL_SCOPES),
                default_scopes=[ALL_SCOPES[0]]),
            revocation_options=RevocationOptions(enabled=True))
        resource_routes = create_protected_resource_routes(
            resource_url=AnyHttpUrl(f"{settings.base_url}/mcp/vector"),
            authorization_servers=[issuer], scopes_supported=list(ALL_SCOPES),
            resource_name="RAG storage")
        if settings.rest_enabled:
            # A REST client discovers the same issuer via its own resource URL;
            # without this it would have no metadata to point at.
            resource_routes += create_protected_resource_routes(
                resource_url=AnyHttpUrl(f"{settings.base_url}/v1"),
                authorization_servers=[issuer], scopes_supported=list(ALL_SCOPES),
                resource_name="RAG storage (REST)")
        async def consent(request):
            return await consent_endpoint(provider, request)

        extra_routes = [
            *auth_routes,
            *resource_routes,
            Route("/authorize/consent", consent, methods=["GET", "POST"]),
        ]
        # The provider is also the token verifier: the services get a verifier
        # backed by the same store, so a bearer token is validated on the way in
        # and the caller's scopes reach `ScopeGuardMiddleware`. Passing `None`
        # here (the old behaviour) left the transport anonymous.
        verifier = ProviderTokenVerifier(provider)
    else:
        provider = None
        verifier = None   # each service builds its own static verifier
    vector = build_vector_server(settings, token_verifier=verifier)
    objects = build_object_server(settings, token_verifier=verifier)

    if not oauth_mode:
        extra_routes = [Route("/authorize/consent", lambda request: _dev_no_consent(settings),
                              methods=["GET", "POST"])]

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with AsyncExitStack() as stack:
            # Both services manage their own session manager lifetimes.
            await stack.enter_async_context(vector.session_manager.run())
            await stack.enter_async_context(objects.session_manager.run())
            logger.info("gateway ready issuer=%s auth_mode=%s", settings.base_url,
                        settings.auth_mode)
            try:
                yield
            finally:
                logger.info("gateway stopping")

    rest_routes = []
    if settings.rest_enabled:
        from starlette.routing import Mount as _Mount
        from rag_mcp.rest import routes as rest_routes_fn

        if verifier is None:
            from rag_mcp.sdk.auth import StaticTokenVerifier

            rest_verifier = StaticTokenVerifier(settings.dev_token,
                                                settings.dev_scope_list)
        else:
            rest_verifier = verifier

        # Mounted under /v1 so the REST surface has one prefix and /v1/openapi
        # can describe it without colliding with the MCP mounts.
        rest_routes = [_Mount("/v1", routes=rest_routes_fn(settings))]

    app = Starlette(
        routes=[
            Route("/healthz", _health(settings)),
            Route("/metrics", _metrics),
            *extra_routes,
            *rest_routes,
            # The service app owns the mount root; asking for a sub-path of "/"
            # would make every request to /mcp/vector a 307 to /mcp/vector/.
            Mount("/mcp/vector", app=vector.streamable_http_app(
                streamable_http_path="/", host=settings.gateway_host)),
            Mount("/mcp/object", app=objects.streamable_http_app(
                streamable_http_path="/", host=settings.gateway_host)),
        ],
        lifespan=lifespan)
    if settings.rest_enabled:
        from rag_mcp.rest import rest_context

        app.state.rest = rest_context(settings)

    app = _MountSlashMiddleware(app)
    if settings.rest_enabled:
        app = _RestAuthMiddleware(
            app, rest_verifier,
            resource_metadata_url=(f"{settings.base_url}/.well-known/"
                                   "oauth-protected-resource/v1")
            if settings.auth_mode.lower() == "oauth" else None)
    return app


def _dev_no_consent(settings: McpSettings):
    return JSONResponse({"detail": "consent is only used with MCP_AUTH_MODE=oauth",
                         "auth_mode": settings.auth_mode}, status_code=404)


def main() -> None:
    """`mcp-gateway` entry point."""
    import uvicorn

    settings = load_settings()
    app = build_app(settings)
    uvicorn.run(app, host=settings.gateway_host, port=settings.gateway_port)


if __name__ == "__main__":
    # Without this the documented `python -m rag_mcp.gateway.main` exits 0 and
    # serves nothing, which reads as a silent success in a deploy script.
    main()
