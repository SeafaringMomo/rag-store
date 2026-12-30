"""Gateway assembly and consent-page tests.

Services are faked at the module boundary (`build_server`), so these pin routing,
auth-mode wiring, the loopback guard and the consent flow — not Milvus or MinIO.
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from rag_store.gateway import main as gateway_main
from rag_store.gateway.consent import consent_endpoint
from rag_store.gateway.oauth_provider import SimpleOAuthProvider
from rag_store.gateway.store import OAuthStore
from rag_store.sdk.settings import Settings


def settings_for(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        gateway_host="127.0.0.1", gateway_port=8765, public_url="",
        # Stated explicitly rather than left to the environment: `Settings`
        # reads `.env` at import, so a checkout with this set to true turned
        # `test_non_loopback_bind_is_refused` red for reasons invisible in the
        # test itself. A test of the safety gate must own its inputs.
        allow_public_bind=False,
        auth_mode="dev", dev_token="test-token",
        dev_scopes="rag:read,rag:write,rag:admin", admin_password="s3cret",
        access_token_ttl=3600, refresh_token_ttl=3600,
        max_body_bytes=8 * 1024 * 1024, max_inline_object_bytes=1024 * 1024,
        presign_ttl=900, service_version="test", mcp_enabled=True,
        audit_database=tmp_path / "audit.sqlite3",
        # Pinned empty: `Settings` reads `.env` at import, so a checkout
        # configured for PostgreSQL would otherwise point the test suite at
        # the deployment's own database.
        database_url="", database_schema="ragstore",
        milvus_uri="http://127.0.0.1:19530", milvus_token="", milvus_database="",
        milvus_collection="tmp_documents", minio_endpoint="127.0.0.1:9000",
        minio_access_key="minioadmin", minio_secret_key="minioadmin",
        minio_bucket="test-documents", minio_secure=False,
        neo4j_uri="bolt://127.0.0.1:7687", neo4j_user="neo4j",
        neo4j_password="pw", neo4j_database="neo4j", neo4j_workspace="")
    base.update(overrides)
    return Settings(**base)


class FakeService:
    """Stands in for an MCPServer: only the surface `build_app` touches."""

    def __init__(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def run():
            yield

        self.session_manager = type("SM", (), {"run": staticmethod(run)})()

    def streamable_http_app(self, **_kwargs):
        return Starlette(routes=[])


def routes_of(app) -> set[str]:
    """Route paths, unwrapping the middleware layers added around the app.

    `build_app` wraps the Starlette app in `_MountSlashMiddleware` (and, with
    REST enabled, `_RestAuthMiddleware`), so the test has to walk down to the
    object that actually owns `.routes`.
    """
    inner = app
    while not hasattr(inner, "routes") and hasattr(inner, "app"):
        inner = inner.app
    return {getattr(route, "path", "") for route in inner.routes}


@pytest.fixture()
def fake_services(monkeypatch):
    # Accept the optional verifier: in oauth mode the gateway passes the OAuth
    # provider down to the services through it.
    monkeypatch.setattr("rag_store.vector.server.build_server",
                        lambda settings, token_verifier=None: FakeService())
    monkeypatch.setattr("rag_store.object.server.build_server",
                        lambda settings, token_verifier=None: FakeService())
    monkeypatch.setattr("rag_store.graph.server.build_server",
                        lambda settings, token_verifier=None: FakeService())


@pytest.fixture()
def provider(tmp_path) -> SimpleOAuthProvider:
    return SimpleOAuthProvider(OAuthStore(tmp_path / "oauth.sqlite3"),
                               admin_password="s3cret", access_ttl=3600,
                               refresh_ttl=3600)


# -------------------------------------------------------------- mounting
def test_dev_mode_mounts_both_services_and_health(fake_services, tmp_path) -> None:
    app = routes_of(gateway_main.build_app(settings_for(tmp_path)))
    assert {"/healthz", "/metrics", "/mcp/vector", "/mcp/object"} <= app
    assert "/token" not in app, "dev mode must not expose an OAuth token endpoint"


def test_oauth_mode_adds_metadata_and_consent(fake_services, tmp_path) -> None:
    app = routes_of(gateway_main.build_app(settings_for(tmp_path, auth_mode="oauth")))
    assert {"/.well-known/oauth-authorization-server", "/token", "/revoke",
            "/authorize", "/authorize/consent"} <= app
    assert any("oauth-protected-resource" in p for p in app)


def test_non_loopback_bind_is_refused(fake_services, tmp_path) -> None:
    with pytest.raises(RuntimeError, match="loopback"):
        gateway_main.build_app(settings_for(tmp_path, gateway_host="0.0.0.0"))


def test_localhost_is_accepted(fake_services, tmp_path) -> None:
    gateway_main.build_app(settings_for(tmp_path, gateway_host="localhost"))


def test_public_bind_requires_the_explicit_opt_in(fake_services, tmp_path) -> None:
    """A container binds 0.0.0.0, but only when the operator says so.

    The default must stay refused: without the opt-in every deployment that
    accidentally sets a non-loopback host would serve bearer tokens over plain
    HTTP.
    """
    with pytest.raises(RuntimeError, match="RAG_STORE_ALLOW_PUBLIC_BIND"):
        gateway_main.build_app(settings_for(tmp_path, gateway_host="0.0.0.0"))


def test_public_bind_opt_in_requires_oauth(fake_services, tmp_path) -> None:
    with pytest.raises(RuntimeError, match="requires RAG_STORE_AUTH_MODE=oauth"):
        gateway_main.build_app(settings_for(tmp_path, gateway_host="0.0.0.0",
                                           allow_public_bind=True))


def test_public_bind_opt_in_requires_an_admin_password(fake_services, tmp_path) -> None:
    with pytest.raises(RuntimeError, match="RAG_STORE_ADMIN_PASSWORD"):
        gateway_main.build_app(settings_for(tmp_path, gateway_host="0.0.0.0",
                                           allow_public_bind=True, auth_mode="oauth",
                                           admin_password=""))


def test_public_bind_with_oauth_and_password_is_allowed(fake_services, tmp_path) -> None:
    """The remaining requirement is a real public URL: the MCP SDK refuses an
    OAuth issuer that is not HTTPS, which is exactly the reverse-proxy setup a
    container is expected to sit behind."""
    gateway_main.build_app(settings_for(
        tmp_path, gateway_host="0.0.0.0", allow_public_bind=True,
        auth_mode="oauth", public_url="https://store.example.com"))


def test_health_reports_protocols_and_mode(fake_services, tmp_path) -> None:
    app = gateway_main.build_app(settings_for(tmp_path))
    client = TestClient(app)
    body = client.get("/healthz").json()
    assert body["service"] == "rag-store"
    assert body["auth_mode"] == "dev"
    assert body["protocols"]["mcp"] == ["/mcp/vector", "/mcp/object", "/mcp/graph"]
    assert body["protocols"]["rest"].endswith("/v1")


def test_oauth_database_sits_beside_the_audit_log(tmp_path) -> None:
    settings = settings_for(tmp_path)
    assert gateway_main.oauth_database(settings) == tmp_path / "oauth.sqlite3"


# --------------------------------------------------------------- consent
def _consent_app(provider: SimpleOAuthProvider) -> Starlette:
    from starlette.routing import Route

    async def consent(request):
        return await consent_endpoint(provider, request)

    return Starlette(routes=[Route("/authorize/consent", consent,
                                   methods=["GET", "POST"])])


def _new_pending(provider: SimpleOAuthProvider) -> str:
    from mcp.server.auth.provider import AuthorizationParams
    from mcp.shared.auth import OAuthClientInformationFull

    client = OAuthClientInformationFull(
        client_id="client-a", redirect_uris=["http://localhost:9/cb"],
        client_name="<script>alert(1)</script>", grant_types=["authorization_code"],
        response_types=["code"], token_endpoint_auth_method="none")
    provider.store.put_client(client)
    params = AuthorizationParams(state="s1", scopes=["rag:read"],
                                 code_challenge="ch", redirect_uri="http://localhost:9/cb",
                                 redirect_uri_provided_explicitly=True)

    async def run():
        return await provider.authorize(client, params)

    url = asyncio.run(run())
    return url.split("request_id=")[1]


def test_consent_escapes_client_supplied_html(provider) -> None:
    request_id = _new_pending(provider)
    body = TestClient(_consent_app(provider)).get(
        f"/authorize/consent?request_id={request_id}").text
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body


def test_consent_page_sets_a_restrictive_csp(provider) -> None:
    request_id = _new_pending(provider)
    response = TestClient(_consent_app(provider)).get(
        f"/authorize/consent?request_id={request_id}")
    assert response.headers["content-security-policy"].startswith("default-src 'none'")
    assert response.headers["cache-control"] == "no-store"


def test_consent_unknown_request_is_404(provider) -> None:
    response = TestClient(_consent_app(provider)).get("/authorize/consent?request_id=nope")
    assert response.status_code == 404


def test_consent_wrong_password_rerenders_without_consuming(provider) -> None:
    request_id = _new_pending(provider)
    client = TestClient(_consent_app(provider))
    response = client.post("/authorize/consent",
                           data={"request_id": request_id, "decision": "approve",
                                 "password": "wrong"})
    assert response.status_code == 403
    assert "incorrect administrator password" in response.text
    assert provider.pending(request_id) is not None, "a wrong password must not spend the request"


def test_consent_rerender_declares_the_length_it_sends(provider) -> None:
    """The 403 re-render used to patch `.body` after the response was built.

    `HTMLResponse` freezes Content-Length at construction, so the patched body
    was longer than the declared length and uvicorn aborted the connection:
    a mistyped password showed a blank page instead of the form. Asserting the
    header matches what `body` actually renders pins the ordering.
    """
    request_id = _new_pending(provider)
    response = TestClient(_consent_app(provider)).post(
        "/authorize/consent",
        data={"request_id": request_id, "decision": "approve", "password": "wrong"})

    rendered = (b'<div class="notice"><p>incorrect administrator password'
                b'</p></div>')
    assert response.content.startswith(b"<!doctype html>")
    assert rendered in response.content
    # The declared length is the length of the whole document, notice included.
    assert response.headers["content-length"] == str(len(response.content))


def test_consent_approve_redirects_with_code(provider) -> None:
    request_id = _new_pending(provider)
    client = TestClient(_consent_app(provider), follow_redirects=False)
    response = client.post("/authorize/consent",
                           data={"request_id": request_id, "decision": "approve",
                                 "password": "s3cret"})
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("http://localhost:9/cb?")
    assert re.search(r"code=[A-Za-z0-9_-]{10,}", location)
    assert "state=s1" in location


def test_consent_deny_redirects_with_access_denied(provider) -> None:
    request_id = _new_pending(provider)
    client = TestClient(_consent_app(provider), follow_redirects=False)
    response = client.post("/authorize/consent",
                           data={"request_id": request_id, "decision": "deny"})
    assert response.status_code == 303
    assert "error=access_denied" in response.headers["location"]


def test_module_entry_starts_the_server(monkeypatch) -> None:
    """`python -m rag_store.gateway.main` must serve, not exit silently.

    Without a `__main__` guard the module imports, exits 0 and starts nothing,
    which a deploy script reads as success.
    """
    import runpy
    import uvicorn

    started = {}

    def fake_run(app, host, port, **kwargs):
        started.update(started=True, host=host, port=port, **kwargs)
        raise SystemExit(0)          # stop before binding a socket

    monkeypatch.setattr(uvicorn, "run", fake_run)
    # Patch `load_settings` on the *settings module* too: `run_module` re-executes
    # the gateway in a fresh namespace, so its `from ... import load_settings`
    # rebinds from the source module and an attribute patched only on
    # `gateway_main` would not be seen. Without this the test read the
    # developer's real `.env`, and a stale `dev` + public-bind config made it
    # fail with the bind guard's RuntimeError.
    monkeypatch.setattr("rag_store.sdk.settings.load_settings",
                        lambda: settings_for(Path("/tmp")))
    monkeypatch.setattr(gateway_main, "load_settings",
                        lambda: settings_for(Path("/tmp")))
    monkeypatch.setattr(gateway_main, "build_app", lambda settings: object())

    with pytest.raises(SystemExit):
        runpy.run_module("rag_store.gateway.main", run_name="__main__")

    assert started["started"] is True
    # uvicorn must not configure logging itself: `main()` installs the JSON
    # handler, and letting uvicorn add its own would print every line twice.
    assert started["log_config"] is None


def test_an_unknown_auth_mode_refuses_to_start(tmp_path) -> None:
    """Every check is `auth_mode == "oauth"`, so a typo used to fall through to
    `dev`: the gateway accepted a static shared token while the operator
    believed OAuth was on. That is a silent downgrade, not a default."""
    import pytest as _pytest

    with _pytest.raises(ValueError, match="not a known mode"):
        settings_for(tmp_path, auth_mode="oatuh")


def test_both_known_auth_modes_still_construct(tmp_path) -> None:
    assert settings_for(tmp_path).auth_mode == "dev"
    assert settings_for(tmp_path, auth_mode="oauth").auth_mode == "oauth"
    # Case and padding are normalised by the gateway, not rejected here.
    assert settings_for(tmp_path, auth_mode=" OAUTH ").auth_mode == " OAUTH "
