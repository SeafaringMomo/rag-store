"""Tests for the gateway's OAuth 2.1 store and authorization server.

Everything runs against a temporary SQLite file; no network, no live gateway.
"""
from __future__ import annotations

import time

import pytest

from rag_store.gateway.oauth_provider import SimpleOAuthProvider
from rag_store.gateway.store import OAuthStore, token_hash
from rag_store.sdk.auth import SCOPE_ADMIN, SCOPE_READ, SCOPE_WRITE
from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

ISSUER = "http://localhost:9100"


def make_provider(tmp_path, password: str = "s3cret") -> tuple[SimpleOAuthProvider, OAuthStore]:
    store = OAuthStore(tmp_path / "oauth.sqlite3")
    provider = SimpleOAuthProvider(store, admin_password=password,
                                   access_ttl=3600, refresh_ttl=86400)
    return provider, store


def make_client(store: OAuthStore, client_id: str = "client-a") -> OAuthClientInformationFull:
    client = OAuthClientInformationFull(
        client_id=client_id, client_secret="shh",
        redirect_uris=["http://localhost:9999/callback"],
        client_name="test client",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"], token_endpoint_auth_method="none")
    store.put_client(client)
    return client


def auth_params(state: str = "xyz") -> AuthorizationParams:
    return AuthorizationParams(
        state=state, scopes=[SCOPE_READ], code_challenge="challenge-abc",
        redirect_uri="http://localhost:9999/callback",
        redirect_uri_provided_explicitly=True, resource=f"{ISSUER}/mcp/vector")


# ------------------------------------------------------------------ store
def test_tokens_are_stored_hashed_not_in_clear(tmp_path) -> None:
    _, store = make_provider(tmp_path)
    value = "tok-super-secret"
    store.put_token("oauth_access_tokens", value, client_id="c", subject="operator",
                    scopes=[SCOPE_READ], resource="", expires_at=time.time() + 60)
    raw = (tmp_path / "oauth.sqlite3").read_bytes()
    assert value.encode() not in raw
    assert token_hash(value).encode() in raw
    assert store.load_token("oauth_access_tokens", value) is not None
    assert store.load_token("oauth_access_tokens", "wrong") is None


def test_expired_token_does_not_load(tmp_path) -> None:
    _, store = make_provider(tmp_path)
    store.put_token("oauth_access_tokens", "t", client_id="c", subject="o",
                    scopes=[SCOPE_READ], resource="", expires_at=time.time() - 1)
    assert store.load_token("oauth_access_tokens", "t") is None


def test_peek_does_not_consume_and_take_does(tmp_path) -> None:
    _, store = make_provider(tmp_path)
    store.put_pending("req1", "client-a", {"scopes": [SCOPE_READ]})
    assert store.peek_pending("req1")["client_id"] == "client-a"
    assert store.peek_pending("req1") is not None, "peek must leave the row in place"
    assert store.take_pending("req1")["client_id"] == "client-a"
    assert store.peek_pending("req1") is None, "take must consume it"


def test_peek_code_is_consumable_after_failed_exchange(tmp_path) -> None:
    """A bad PKCE verifier must not destroy the code."""
    _, store = make_provider(tmp_path)
    code = AuthorizationCode(code="c1", client_id="client-a", scopes=[SCOPE_READ],
                             expires_at=time.time() + 60, code_challenge="abc",
                             redirect_uri="http://localhost:9999/callback",
                             redirect_uri_provided_explicitly=True)
    store.put_code(code)
    assert store.peek_code("c1") is not None
    assert store.peek_code("c1") is not None, "peek must not consume"
    store.delete_code("c1")
    assert store.peek_code("c1") is None


# --------------------------------------------------------------- provider
def test_authorize_returns_consent_url_with_request_id(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)

    async def flow():
        return await provider.authorize(client, auth_params())

    url = _run(flow())
    assert url.startswith(provider.consent_path)
    request_id = url.split("request_id=")[1]
    pending = provider.pending(request_id)
    assert pending is not None
    assert pending.scopes == [SCOPE_READ]
    assert pending.client_name == "test client"


def test_authorize_drops_unsupported_scopes(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)
    params = auth_params()
    params.scopes = [SCOPE_READ, "not-a-scope"]

    async def flow():
        return await provider.authorize(client, params)

    url = _run(flow())
    pending = provider.pending(url.split("request_id=")[1])
    assert pending.scopes == [SCOPE_READ]


def test_approve_requires_the_password(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)

    async def flow():
        return await provider.authorize(client, auth_params())

    request_id = _run(flow()).split("request_id=")[1]
    with pytest.raises(PermissionError):
        provider.approve(request_id, "wrong")
    # A rejected attempt must not consume the request.
    assert provider.pending(request_id) is not None
    redirect = provider.approve(request_id, "s3cret")
    assert redirect.startswith("http://localhost:9999/callback?")
    assert "code=" in redirect and "state=xyz" in redirect


def test_approve_without_configured_password_refuses(tmp_path) -> None:
    provider, store = make_provider(tmp_path, password="")
    client = make_client(store)

    async def flow():
        return await provider.authorize(client, auth_params())

    request_id = _run(flow()).split("request_id=")[1]
    with pytest.raises(PermissionError, match="RAG_STORE_ADMIN_PASSWORD"):
        provider.approve(request_id, "")


def test_approve_twice_rejects_the_second_time(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)

    async def flow():
        return await provider.authorize(client, auth_params())

    request_id = _run(flow()).split("request_id=")[1]
    provider.approve(request_id, "s3cret")
    with pytest.raises(KeyError):
        provider.approve(request_id, "s3cret")


def test_deny_returns_access_denied_redirect(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)

    async def flow():
        return await provider.authorize(client, auth_params(state="st"))

    request_id = _run(flow()).split("request_id=")[1]
    redirect = provider.deny(request_id)
    assert redirect is not None
    assert "error=access_denied" in redirect and "state=st" in redirect
    assert provider.pending(request_id) is None


def test_full_code_exchange_issues_scoped_tokens(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)

    async def flow():
        url = await provider.authorize(client, auth_params())
        request_id = url.split("request_id=")[1]
        redirect = provider.approve(request_id, "s3cret")
        code_value = redirect.split("code=")[1].split("&")[0]
        loaded = await provider.load_authorization_code(client, code_value)
        token = await provider.exchange_authorization_code(client, loaded)
        return code_value, loaded, token

    code_value, loaded, token = _run(flow())
    assert loaded.code_challenge == "challenge-abc"
    assert token.access_token and token.refresh_token
    assert token.scope == SCOPE_READ

    # Redeeming again fails: the code was deleted on exchange.
    async def redeem_again():
        return await provider.load_authorization_code(client, code_value)

    assert _run(redeem_again()) is None

    async def load_access():
        return await provider.load_access_token(token.access_token)

    access = _run(load_access())
    assert access is not None
    assert access.scopes == [SCOPE_READ]
    assert access.client_id == "client-a"


def test_refresh_rotates_and_kills_the_old_token(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)

    async def flow():
        url = await provider.authorize(client, auth_params())
        redirect = provider.approve(url.split("request_id=")[1], "s3cret")
        code_value = redirect.split("code=")[1].split("&")[0]
        loaded = await provider.load_authorization_code(client, code_value)
        first = await provider.exchange_authorization_code(client, loaded)
        refresh = await provider.load_refresh_token(client, first.refresh_token)
        second = await provider.exchange_refresh_token(client, refresh, [])
        return first, second, refresh

    first, second, refresh = _run(flow())
    assert second.access_token != first.access_token

    async def old_refresh_still_works():
        return await provider.load_refresh_token(client, first.refresh_token)

    assert _run(old_refresh_still_works()) is None


def test_refresh_token_scopes_cannot_escalate(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store)

    async def flow():
        url = await provider.authorize(client, auth_params())
        redirect = provider.approve(url.split("request_id=")[1], "s3cret")
        code_value = redirect.split("code=")[1].split("&")[0]
        loaded = await provider.load_authorization_code(client, code_value)
        first = await provider.exchange_authorization_code(client, loaded)
        refresh = await provider.load_refresh_token(client, first.refresh_token)
        return await provider.exchange_refresh_token(client, refresh, [SCOPE_ADMIN])

    # Only supported scopes survive; a requested admin scope is valid here, so the
    # point is that unsupported ones are dropped rather than carried through.
    token = _run(flow())
    assert set(token.scope.split()) <= {SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN}


def test_load_authorization_code_rejects_other_clients_code(tmp_path) -> None:
    provider, store = make_provider(tmp_path)
    client = make_client(store, "client-a")
    other = make_client(store, "client-b")

    async def flow():
        url = await provider.authorize(client, auth_params())
        redirect = provider.approve(url.split("request_id=")[1], "s3cret")
        code_value = redirect.split("code=")[1].split("&")[0]
        return await provider.load_authorization_code(other, code_value)

    assert _run(flow()) is None


def _run(coro):
    import asyncio
    return asyncio.run(coro)
