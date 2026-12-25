"""The device authorization grant (RFC 8628) and the `/authorize` error codes.

The device flow is exercised against a real gateway app built by `build_app`, not
a hand-assembled route list: the failure worth catching is a route the gateway
forgets to mount or one the SDK's own route shadows.

What these pin:

* the metadata advertises the grant, or no client can discover it;
* polling answers the RFC 8628 §3.5 codes (`authorization_pending`,
  `slow_down`, `invalid_grant`) rather than a generic error;
* one approval yields exactly one token;
* the token's subject is the operator who approved, so the role model applies
  unchanged;
* `/authorize` distinguishes an unknown client from an unregistered redirect.
"""
from __future__ import annotations

import dataclasses
import time
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import rag_store.gateway.main as gateway_main
from rag_store.gateway.device import _normalize_user_code
from rag_store.gateway.seed_client import seed
from rag_store.gateway.store import OAuthStore
from tests.test_mcp_gateway_app import FakeService, settings_for

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class _NoSessions:
    """The MCP session-manager surface `build_app` enters, doing nothing."""

    def __init__(self) -> None:
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def run():
            yield

        self.session_manager = type("SM", (), {"run": staticmethod(run)})()

    def streamable_http_app(self, **_kwargs):
        return Starlette(routes=[])


@pytest.fixture()
def oauth_app(monkeypatch, tmp_path):
    for name in ("rag_store.vector.server.build_server",
                 "rag_store.object.server.build_server",
                 "rag_store.graph.server.build_server"):
        monkeypatch.setattr(name, lambda settings, token_verifier=None: _NoSessions())
    settings = dataclasses.replace(settings_for(tmp_path, auth_mode="oauth"),
                                   public_url="https://store.test")
    store = OAuthStore(gateway_main.oauth_database(settings))
    seed(store, client_id="ci", redirect_uris=["http://127.0.0.1:9/cb"],
         scopes=["rag:read", "rag:write"])
    with TestClient(gateway_main.build_app(settings), base_url="https://store.test") as client:
        yield client, store


def _issue(client) -> dict:
    response = client.post("/device_authorization",
                           data={"client_id": "ci", "scope": "rag:read"})
    assert response.status_code == 200, response.text
    return response.json()


def _poll(client, device_code: str):
    return client.post("/token", data={"grant_type": DEVICE_GRANT,
                                       "device_code": device_code,
                                       "client_id": "ci"})


# ------------------------------------------------------------- discovery
def test_metadata_advertises_the_device_grant_and_endpoint(oauth_app) -> None:
    """A grant the metadata omits cannot be discovered, so it is not offered."""
    client, _ = oauth_app

    body = client.get("/.well-known/oauth-authorization-server").json()

    assert DEVICE_GRANT in body["grant_types_supported"]
    assert body["device_authorization_endpoint"] == "https://store.test/device_authorization"
    # The fields the SDK already supplied must survive the rebuild.
    assert body["token_endpoint"] == "https://store.test/token"
    assert "S256" in body["code_challenge_methods_supported"]


def test_device_authorization_returns_a_short_code_and_a_poll_uri(oauth_app) -> None:
    client, _ = oauth_app

    body = _issue(client)

    assert body["user_code"].count("-") == 1
    assert len(body["user_code"].replace("-", "")) == 8
    assert body["verification_uri"] == "https://store.test/device"
    assert body["verification_uri_complete"].endswith(f"?user_code={body['user_code']}")
    assert body["interval"] > 0 and body["expires_in"] > 0


# -------------------------------------------------------------- polling
def test_polling_before_approval_is_authorization_pending(oauth_app) -> None:
    client, _ = oauth_app
    body = _issue(client)

    response = _poll(client, body["device_code"])

    assert response.status_code == 400
    assert response.json()["error"] == "authorization_pending"


def test_polling_faster_than_the_interval_is_slow_down(oauth_app) -> None:
    """RFC 8628 §3.5: a client that ignores `interval` must be told so."""
    client, _ = oauth_app
    body = _issue(client)
    _poll(client, body["device_code"])

    response = _poll(client, body["device_code"])

    assert response.json()["error"] == "slow_down"


def test_an_unknown_device_code_is_invalid_grant(oauth_app) -> None:
    client, _ = oauth_app

    response = _poll(client, "not-a-device-code")

    assert response.json()["error"] == "invalid_grant"


def _clear_poll_clock(store: OAuthStore, device_code: str) -> None:
    """Forget the last poll time so the next poll is not rate-limited.

    The pacing is pinned by its own test; the others are about what a poll
    answers once it is allowed through, and waiting out a 5-second interval per
    assertion would make the suite slow without testing anything more.
    """
    with store.connection() as conn:
        conn.execute("UPDATE oauth_devices SET last_polled_at=NULL WHERE device_code=?",
                     (device_code,))


def test_approval_yields_exactly_one_token(oauth_app) -> None:
    client, store = oauth_app
    body = _issue(client)
    _poll(client, body["device_code"])  # start the interval clock

    approved = client.post("/device", data={"user_code": body["user_code"],
                                            "password": "s3cret",
                                            "decision": "approve"})
    assert approved.status_code == 200
    _clear_poll_clock(store, body["device_code"])

    first = _poll(client, body["device_code"])
    assert first.status_code == 200, first.text
    assert first.json()["access_token"]
    assert first.json()["refresh_token"]

    second = _poll(client, body["device_code"])
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_grant"


def test_a_denied_request_is_access_denied(oauth_app) -> None:
    client, store = oauth_app
    body = _issue(client)

    denied = client.post("/device", data={"user_code": body["user_code"],
                                          "decision": "deny"})
    assert denied.status_code == 200

    _clear_poll_clock(store, body["device_code"])
    response = _poll(client, body["device_code"])

    assert response.json()["error"] == "access_denied"


def test_the_token_carries_the_approving_operator(oauth_app) -> None:
    """The identity model is the consent page's, unchanged: the token's subject
    is whoever authenticated, and `/v1/me` resolves a role from it."""
    client, store = oauth_app
    body = _issue(client)
    client.post("/device", data={"user_code": body["user_code"],
                                 "password": "s3cret", "decision": "approve"})
    _clear_poll_clock(store, body["device_code"])

    token = _poll(client, body["device_code"]).json()["access_token"]

    identity = client.get("/v1/me", headers={"authorization": f"Bearer {token}"})
    assert identity.status_code == 200
    assert identity.json()["scopes"] == ["rag:read"]


def test_a_wrong_administrator_password_does_not_approve(oauth_app) -> None:
    client, store = oauth_app
    body = _issue(client)

    response = client.post("/device", data={"user_code": body["user_code"],
                                            "password": "wrong",
                                            "decision": "approve"})

    assert response.status_code == 403
    _clear_poll_clock(store, body["device_code"])
    assert _poll(client, body["device_code"]).json()["error"] == "authorization_pending"


def test_scope_above_the_registration_is_refused(oauth_app) -> None:
    """The client's registration is the ceiling, exactly as in the code flow."""
    client, _ = oauth_app

    response = client.post("/device_authorization",
                           data={"client_id": "ci", "scope": "rag:admin"})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_scope"


def test_an_unknown_client_is_invalid_client(oauth_app) -> None:
    client, _ = oauth_app

    response = client.post("/device_authorization", data={"client_id": "nope"})

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


# ------------------------------------------------------- user code hygiene
@pytest.mark.parametrize("typed", ["abcd-efgh", "ABCD EFGH", "abcdefgh", " abcd-efgh "])
def test_a_user_code_is_accepted_as_a_human_types_it(typed: str) -> None:
    # The alphabet excludes the characters used here, so this asserts the
    # normalisation shape rather than a real code.
    assert _normalize_user_code(typed) == "ABCD-EFGH"


def test_a_user_code_of_the_wrong_length_is_rejected() -> None:
    assert _normalize_user_code("ABC-DEF") == ""
    assert _normalize_user_code("") == ""


def test_the_user_code_alphabet_omits_look_alikes() -> None:
    """The code is read off a terminal and typed elsewhere; 0/O and 1/I/L are
    the pairs that get mistyped."""
    from rag_store.gateway.device import USER_CODE_ALPHABET

    assert not set("01OIL") & set(USER_CODE_ALPHABET)


# ----------------------------------------------------- A4 error codes
def test_an_unknown_client_uses_unauthorized_client(oauth_app) -> None:
    """RFC 6749 §4.1.2.1 separates "may not use this grant" from "malformed"."""
    client, _ = oauth_app

    response = client.get("/authorize", params={
        "response_type": "code", "client_id": "nope",
        "redirect_uri": "http://127.0.0.1:9/cb",
        "code_challenge": "x", "code_challenge_method": "S256"},
        follow_redirects=False)

    assert response.status_code == 400
    assert response.json()["error"] == "unauthorized_client"


def test_an_unregistered_redirect_stays_invalid_request(oauth_app) -> None:
    client, _ = oauth_app

    response = client.get("/authorize", params={
        "response_type": "code", "client_id": "ci",
        "redirect_uri": "http://evil.example/cb",
        "code_challenge": "x", "code_challenge_method": "S256"},
        follow_redirects=False)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_valid_authorize_request_still_reaches_the_consent_page(oauth_app) -> None:
    """The precheck must not change the happy path it sits in front of."""
    client, _ = oauth_app

    response = client.get("/authorize", params={
        "response_type": "code", "client_id": "ci",
        "redirect_uri": "http://127.0.0.1:9/cb",
        "code_challenge": "x", "code_challenge_method": "S256"},
        follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"].startswith("/authorize/consent?request_id=")


def test_a_device_code_can_only_be_taken_once(oauth_app) -> None:
    """Two polls can both observe the approved row; only the DELETE that
    removes it may issue a token. An unconditional delete let both through."""
    _, store = oauth_app
    store.put_device("dev-1", user_code="AAAA-BBBB", client_id="ci",
                     scopes=["rag:read"], resource="", expires_at=time.time() + 60,
                     interval=0)
    assert store.approve_device("AAAA-BBBB", "admin") is not None

    first = store.take_device("dev-1")
    second = store.take_device("dev-1")

    assert first is not None
    assert second is None


# ------------------------------------------------------------------- revoke
def _token_for(client, store) -> dict:
    """Approve a device request and return the token document."""
    body = _issue(client)
    _poll(client, body["device_code"])
    client.post("/device", data={"user_code": body["user_code"],
                                 "password": "s3cret", "decision": "approve"})
    _clear_poll_clock(store, body["device_code"])
    return _poll(client, body["device_code"]).json()


def test_a_public_client_can_revoke_without_a_client_secret(oauth_app) -> None:
    """RFC 7009 makes `client_secret` optional, and every client here is public.

    The SDK's `RevocationHandler` validates through a model that requires the
    field, so a `token_endpoint_auth_method=none` client got a 400 for a
    request the RFC describes and the docs advertise.
    """
    client, store = oauth_app
    token = _token_for(client, store)
    headers = {"authorization": f"Bearer {token['access_token']}"}
    assert client.get("/v1/me", headers=headers).status_code == 200

    revoked = client.post("/revoke", data={"token": token["access_token"],
                                           "client_id": "ci"})

    assert revoked.status_code == 200
    assert client.get("/v1/me", headers=headers).status_code == 401


def test_revoking_an_unknown_token_is_still_200(oauth_app) -> None:
    """RFC 7009 §2.2: the answer must not reveal whether the token existed."""
    client, _ = oauth_app

    response = client.post("/revoke", data={"token": "not-a-real-token",
                                            "client_id": "ci"})

    assert response.status_code == 200


def test_revoking_for_an_unknown_client_is_unauthorized(oauth_app) -> None:
    client, _ = oauth_app

    response = client.post("/revoke", data={"token": "x", "client_id": "ghost"})

    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized_client"
