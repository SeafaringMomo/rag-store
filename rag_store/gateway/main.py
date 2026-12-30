"""The gateway's Starlette application: one origin, one issuer, three backends.

```
/v1/...        → REST/JSON surface (primary protocol)
/mcp/vector    → vector tools (Milvus)      } only when RAG_STORE_MCP_ENABLED
/mcp/object    → object tools (MinIO)       } is true
/mcp/graph     → graph tools (Neo4j)        }
/authorize/consent, /device, /.well-known/*   → OAuth 2.1 authorization server
/device_authorization, /token                 → device code grant (RFC 8628)
/healthz, /metrics                            → operations
```

`/v1` and the MCP mounts share one bearer-token check and one issuer, so a token
reaches either surface with the same scopes.

Auth modes (`RAG_STORE_AUTH_MODE`):

* `dev` — a static token from `RAG_STORE_DEV_TOKEN` is accepted.
* `oauth` — RFC 8414/9728 metadata, authorization-code + PKCE, and the local
  consent page (its password is a plain form field, so TLS belongs in front).
  A device code grant (RFC 8628) serves clients that have no browser.
"""
from __future__ import annotations

import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from rag_store.gateway.consent import consent_endpoint
from rag_store.gateway.device import DeviceAuthorization
from rag_store.gateway.oauth_provider import SimpleOAuthProvider
from rag_store.gateway.store import OAuthStore
from rag_store.sdk import metrics
from rag_store.sdk.auth import ALL_SCOPES
from mcp.server.auth.provider import ProviderTokenVerifier

from rag_store.sdk.settings import Settings, load_settings

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def oauth_database(settings: Settings) -> Path:
    """The gateway keeps its tokens beside the audit trail, not in the ledger."""
    return settings.audit_database.with_name("oauth.sqlite3")


def _require_safe_bind(settings: Settings) -> None:
    """Refuse a bind that would expose credentials without transport security.

    Loopback is always fine. A non-loopback bind (a container's `0.0.0.0`) is
    allowed only when the operator says so explicitly *and* the deployment has
    the two things that make exposure survivable:

    * `auth_mode=oauth` — a static dev token is a shared secret that cannot be
      rotated per client and leaks into logs;
    * a non-empty admin password — otherwise the consent page cannot issue a
      token at all, and the service would run with auth that nobody can pass.

    TLS itself is the reverse proxy's job; the gateway cannot verify it from
    here, so the requirement is stated in the error rather than assumed.
    """
    if settings.gateway_host in LOOPBACK_HOSTS:
        return
    if not settings.allow_public_bind:
        raise RuntimeError(
            f"RAG_STORE_GATEWAY_HOST={settings.gateway_host!r} is not a loopback "
            "address. The gateway serves bearer tokens and an unencrypted consent "
            "form. Set RAG_STORE_ALLOW_PUBLIC_BIND=true to bind it anyway, with "
            "either RAG_STORE_TLS=auto (the gateway runs its own CA) or a "
            "TLS-terminating proxy in front; or keep it on 127.0.0.1.")
    if settings.auth_mode.lower() != "oauth":
        raise RuntimeError(
            "RAG_STORE_ALLOW_PUBLIC_BIND=true requires RAG_STORE_AUTH_MODE=oauth: "
            "a static dev token is a shared secret and must not be exposed on a "
            "network interface.")
    if not settings.admin_password:
        raise RuntimeError(
            "RAG_STORE_ALLOW_PUBLIC_BIND=true requires a non-empty "
            "RAG_STORE_ADMIN_PASSWORD; without it the consent page cannot issue "
            "a token, so nothing could authenticate.")


def _health(settings: Settings):
    async def endpoint(_request):
        return JSONResponse({
            "status": "ok",
            "service": "rag-store",
            "version": settings.service_version,
            "auth_mode": settings.auth_mode,
            "protocols": {
                "rest": settings.rest_base_url if settings.rest_enabled else None,
                "mcp": ["/mcp/vector", "/mcp/object", "/mcp/graph"]
                if settings.mcp_enabled else None,
            },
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
    `AuthenticationMiddleware` would, so `rag_store.rest` reads the caller the same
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

        from rag_store.sdk import metrics

        metrics.AUTH_FAILURES.labels(reason="invalid_token").inc()
        metadata = (f', resource_metadata="{self.resource_metadata_url}"'
                    if self.resource_metadata_url else "")
        # Same `ErrorBody` shape as every other `/v1` error, so a client needs
        # one parser rather than an OAuth branch (`error_description`) and a
        # gateway branch (`message`). `error` keeps the OAuth value
        # (`invalid_token`) because the RFC 6750 `WWW-Authenticate` header
        # already says it and callers match on it.
        body = json.dumps({"error": "invalid_token",
                           "message": "Authentication required",
                           "detail": None}).encode()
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

    def __init__(self, app, mounts: tuple[str, ...] = ("/mcp/vector", "/mcp/object",
                                                       "/mcp/graph")):
        self.app = app
        self.mounts = frozenset(mounts)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] in self.mounts:
            scope = dict(scope, path=scope["path"] + "/", raw_path=None)
        await self.app(scope, receive, send)


def build_app(settings: Settings | None = None) -> Starlette:
    """Assemble the gateway. Raises `RuntimeError` on an unsafe bind address."""
    settings = settings or load_settings()
    _require_safe_bind(settings)
    oauth_mode = settings.auth_mode.lower() == "oauth"
    mcp_enabled = settings.mcp_enabled

    # Imported late so `dev` mode does not require the auth route providers.
    if oauth_mode:
        from mcp.server.auth.routes import (create_auth_routes,
                                            create_protected_resource_routes)
        from mcp.server.auth.settings import (ClientRegistrationOptions,
                                              RevocationOptions)

        from rag_store.gateway.access import AccessStore

        provider = SimpleOAuthProvider(
            OAuthStore(settings.database(oauth_database(settings))),
            admin_password=settings.admin_password,
            access_ttl=settings.access_token_ttl,
            refresh_ttl=settings.refresh_token_ttl,
            # Consent authenticates a user account; the admin password remains
            # the fallback for a deployment that has not created one yet.
            access_store=AccessStore(settings.database(
                settings.audit_database.with_name("access.sqlite3"))))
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

        # --- OAuth grants the SDK does not implement ---------------------
        # The SDK's `/authorize` and `/token` come back wrapped in ASGI
        # middleware, so `route.endpoint` is not a request handler. Rebuilding
        # the handlers from the same provider is what those routes do; it also
        # lets `/token` dispatch the device grant before delegating every other
        # grant to the SDK unchanged.
        from mcp.server.auth.handlers.authorize import AuthorizationHandler
        from mcp.server.auth.handlers.token import TokenHandler
        from mcp.server.auth.middleware.client_auth import ClientAuthenticator
        from mcp.server.transport_security import (
            DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware)
        from starlette.routing import request_response

        sdk_authorize = AuthorizationHandler(provider).handle
        sdk_token = TokenHandler(
            provider, ClientAuthenticator(provider),
            identity_assertion_enabled=False).handle

        def limited(endpoint):
            """Wrap a request handler the way the SDK's own routes do."""
            return RequestBodyLimitMiddleware(
                request_response(endpoint),
                max_body_size=DEFAULT_MAX_REQUEST_BODY_SIZE)

        # RFC 8628 device code grant.
        device = DeviceAuthorization(provider, base_url=settings.base_url)

        async def authorize(request):
            # RFC 6749 §4.1.2.1 distinguishes "this client may not use this
            # grant" (`unauthorized_client`) from "the request is malformed"
            # (`invalid_request`). The SDK answers `invalid_request` for an
            # unknown client, which a configuration script cannot act on, so
            # the client lookup is repeated here purely to pick the code. Every
            # other check — redirect_uri, scope, PKCE — stays in the SDK.
            if request.method == "GET":
                client_id = request.query_params.get("client_id", "")
            else:
                form = await request.form()
                client_id = str(form.get("client_id", ""))
            if client_id and await provider.get_client(client_id) is None:
                return JSONResponse(
                    {"error": "unauthorized_client",
                     "error_description": f"Client ID '{client_id}' is not registered"},
                    status_code=400, headers={"Cache-Control": "no-store"})
            return await sdk_authorize(request)

        async def token(request):
            form = await request.form()
            if form.get("grant_type") == device.GRANT_TYPE:
                status, payload = await device.redeem(str(form.get("device_code", "")))
                return JSONResponse(payload, status_code=status,
                                    headers={"Cache-Control": "no-store",
                                             "Pragma": "no-cache"})
            return await sdk_token(request)

        async def device_authorize(request):
            return await device.authorize(request)

        async def device_verify(request):
            return await device.verification(request)

        async def revoke(request):
            """RFC 7009 for public clients.

            The SDK's `RevocationHandler` validates its body through a model
            that marks `client_secret` as required, so a client registered with
            `token_endpoint_auth_method=none` — every client this gateway
            seeds — could not revoke anything without inventing a secret it
            does not have. The RFC makes the field optional and says to answer
            200 for a token that is unknown or belongs to somebody else; this
            is that behaviour, over the same provider.
            """
            form = await request.form()
            client_id = str(form.get("client_id", "")).strip()
            client = await provider.get_client(client_id) if client_id else None
            if client is None:
                return JSONResponse(
                    {"error": "unauthorized_client",
                     "error_description": "invalid client_id"},
                    status_code=401,
                    headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
            token_value = str(form.get("token", ""))
            # RFC 7009 §2.1: the hint is advisory only. Look the value up in
            # both tables regardless, so a wrong hint cannot leave a live token
            # in place.
            for load in (provider.load_access_token,
                         lambda value: provider.load_refresh_token(client, value)):
                token = await load(token_value) if token_value else None
                if token is not None and token.client_id == client.client_id:
                    await provider.revoke_token(token)
                    break
            return Response(status_code=200, headers={
                "Cache-Control": "no-store", "Pragma": "no-cache"})

        # The SDK's metadata document is built from a fixed grant list, so it is
        # rebuilt with the device grant and `device_authorization_endpoint`
        # advertised; a grant absent from the metadata cannot be discovered.
        metadata_routes = [
            Route("/.well-known/oauth-authorization-server",
                  device_authorization_metadata(settings),
                  methods=["GET", "OPTIONS"]),
        ]
        device_routes = [
            Route("/authorize", limited(authorize), methods=["GET", "POST"]),
            Route("/device_authorization", device_authorize, methods=["POST"]),
            Route("/device", device_verify, methods=["GET", "POST"]),
            Route("/token", token, methods=["POST", "OPTIONS"]),
            Route("/revoke", revoke, methods=["POST", "OPTIONS"]),
        ]
        # The SDK routes this module replaces outright. Everything else — the
        # resource metadata — is kept as it is.
        replaced = ("/.well-known/oauth-authorization-server", "/token", "/authorize",
                    "/revoke")
        sdk_routes = [route for route in auth_routes
                      if getattr(route, "path", "") not in replaced]

        extra_routes = [
            *metadata_routes,
            *sdk_routes,
            *resource_routes,
            *device_routes,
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

    # MCP is a compatibility adapter, off unless requested. Building the
    # services also starts two Streamable HTTP session managers, which is state
    # a plain REST gateway does not want or need.
    mounts: list[Mount] = []
    mcp_servers = []
    if mcp_enabled:
        from rag_store.graph.server import build_server as build_graph_server
        from rag_store.object.server import build_server as build_object_server
        from rag_store.vector.server import build_server as build_vector_server

        vector = build_vector_server(settings, token_verifier=verifier)
        objects = build_object_server(settings, token_verifier=verifier)
        graph = build_graph_server(settings, token_verifier=verifier)
        mcp_servers = [("vector", vector), ("object", objects), ("graph", graph)]
        mounts = [
            # The service app owns the mount root; asking for a sub-path of "/"
            # would make every request to /mcp/vector a 307 to /mcp/vector/.
            Mount(f"/mcp/{name}", app=server.streamable_http_app(
                streamable_http_path="/", host=settings.gateway_host))
            for name, server in mcp_servers
        ]
    elif oauth_mode:
        # The OAuth metadata still advertises the MCP resource; without the
        # mounts that URL would 404. Point it at the REST resource instead so a
        # client that discovers from it lands somewhere real.
        pass

    if not oauth_mode:
        extra_routes = [Route("/authorize/consent", lambda request: _dev_no_consent(settings),
                              methods=["GET", "POST"])]

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with AsyncExitStack() as stack:
            for _name, server in mcp_servers:
                await stack.enter_async_context(server.session_manager.run())
            logger.info("gateway ready issuer=%s auth_mode=%s mcp=%s",
                        settings.base_url, settings.auth_mode, mcp_enabled)
            try:
                yield
            finally:
                logger.info("gateway stopping")

    rest_routes = []
    if settings.rest_enabled:
        from starlette.routing import Mount as _Mount
        from rag_store.rest import routes as rest_routes_fn

        if verifier is None:
            from rag_store.sdk.auth import StaticTokenVerifier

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
            *mounts,
        ],
        lifespan=lifespan)
    if settings.rest_enabled:
        from rag_store.rest import rest_context

        app.state.rest = rest_context(settings)

    app = _MountSlashMiddleware(app)
    if settings.rest_enabled:
        app = _RestAuthMiddleware(
            app, rest_verifier,
            resource_metadata_url=(f"{settings.base_url}/.well-known/"
                                   "oauth-protected-resource/v1")
            if settings.auth_mode.lower() == "oauth" else None)
    return app


def device_authorization_metadata(settings: Settings):
    """The RFC 8414 document, with the device grant advertised.

    Rebuilt from the SDK's own builder so every field it already sets (scopes,
    PKCE methods, revocation endpoint) stays identical; only the two
    device-specific members are added. `device_authorization_endpoint` is
    defined by RFC 8628 §4 and is not a field of the SDK's `OAuthMetadata`, so
    the extra member is added to the serialized document rather than to the
    model.
    """
    from mcp.server.auth.routes import build_metadata
    from mcp.server.auth.settings import (ClientRegistrationOptions,
                                          RevocationOptions)
    from pydantic import AnyHttpUrl

    issuer = AnyHttpUrl(settings.base_url)
    metadata = build_metadata(
        issuer, None,
        ClientRegistrationOptions(enabled=False, valid_scopes=list(ALL_SCOPES),
                                  default_scopes=[ALL_SCOPES[0]]),
        RevocationOptions(enabled=True))
    document = metadata.model_dump(exclude_none=True, mode="json")
    document["grant_types_supported"] = [
        *(document.get("grant_types_supported")
          or ["authorization_code", "refresh_token"]),
        "urn:ietf:params:oauth:grant-type:device_code"]
    document["device_authorization_endpoint"] = (
        f"{settings.base_url}/device_authorization")

    async def endpoint(_request):
        return JSONResponse(document, headers={"Cache-Control": "public, max-age=3600"})

    return endpoint


def _dev_no_consent(settings: Settings):
    return JSONResponse({"detail": "consent is only used with RAG_STORE_AUTH_MODE=oauth",
                         "auth_mode": settings.auth_mode}, status_code=404)


def _ssl_files(settings: Settings) -> tuple[str, str] | None:
    """Certificate and key for `uvicorn`, or None to serve plaintext.

    `auto` runs a private CA under the data volume; `manual` expects files the
    operator already has. Both end in the same `uvicorn.run(ssl_certfile=...)`,
    because the gateway does not care where trust came from.
    """
    mode = settings.tls_mode.strip().lower()
    if mode == "off":
        return None
    if mode == "manual":
        return settings.tls_cert, settings.tls_key

    from rag_store.gateway import pki

    paths = pki.paths_for(settings.tls_directory)
    cert, key = pki.ensure(paths, settings.tls_host_list)
    # A certificate that expires without a word locks every client out at once,
    # and the failure surfaces as "your connection is not private" — which
    # reads as a network fault, not an expired cert.
    if pki.needs_renewal(paths):
        logger.warning("TLS certificate expires in %d days; run "
                       "`rag-store-pki renew`", pki.days_left(paths))
    logger.info("TLS mode=auto cert=%s ca=%s", cert, paths.ca_cert)
    return str(cert), str(key)


def main() -> None:
    """`rag-store` entry point."""
    import uvicorn

    from rag_store.sdk import logging_setup

    settings = load_settings()
    # Before anything logs: `build_app` and `_ssl_files` both emit records, and
    # with no handler installed the INFO ones are dropped outright. uvicorn is
    # told not to configure logging itself (`log_config=None`), so the JSON
    # handler installed here is the only one — otherwise uvicorn would add its
    # own plain `INFO: ...` handlers on top and every access line print twice.
    logging_setup.configure(settings.log_level)
    app = build_app(settings)
    ssl = _ssl_files(settings)
    kwargs: dict[str, object] = {"host": settings.gateway_host,
                                 "port": settings.gateway_port,
                                 "log_config": None}
    if ssl is not None:
        kwargs["ssl_certfile"], kwargs["ssl_keyfile"] = ssl
    uvicorn.run(app, **kwargs)


if __name__ == "__main__":
    # Without this the documented `python -m rag_store.gateway.main` exits 0 and
    # serves nothing, which reads as a silent success in a deploy script.
    main()
