"""OAuth 2.1 authorization server for the gateway.

The gateway is both the authorization server and the resource server. Since it
serves a single local operator, the flow is the usual authorization-code with
PKCE (S256, mandatory) plus one extra step: after `/authorize` validates the
request, the operator confirms it on a local consent page. Nothing is issued
without that confirmation, which is what makes a stolen client_id harmless.

Endpoints are registered by the SDK (`create_auth_routes`), so their paths and
metadata are whatever the MCP authorization spec expects; this module supplies
the provider they call into.
"""
from __future__ import annotations

import hmac
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from mcp.server.auth.provider import (AccessToken, AuthorizationCode,
                                      AuthorizationParams, AuthorizeError,
                                      OAuthAuthorizationServerProvider,
                                      RefreshToken, TokenError)
from mcp.shared.auth import (InvalidScopeError, OAuthClientInformationFull,
                             OAuthToken)

from rag_store.gateway.store import OAuthStore, access_token_from_row, new_secret, refresh_token_from_row
from rag_store.sdk.auth import ALL_SCOPES

logger = logging.getLogger(__name__)

# Consent pages expire quickly; the user is looking at one right now.
PENDING_TTL = 600
# Authorization codes are short lived per RFC 6749 §4.1.2.
CODE_TTL = 120


@dataclass
class PendingAuthorization:
    request_id: str
    client_id: str
    client_name: str
    scopes: list[str]
    resource: str | None


class SimpleOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """Local single-operator authorization server backed by SQLite."""

    def __init__(self, store: OAuthStore, *, admin_password: str, access_ttl: int,
                 refresh_ttl: int, consent_path: str = "/authorize/consent",
                 access_store=None):
        self.store = store
        self._admin_password = admin_password
        # When an access store is configured, the consent page authenticates a
        # *user* and the token carries that subject. Without one, the gateway is
        # a single-operator deployment and the admin password is the identity.
        self._access_store = access_store
        self.access_ttl = access_ttl
        self.refresh_ttl = refresh_ttl
        self.consent_path = consent_path

    # ------------------------------------------------------------ clients
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.store.get_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Scope is the ceiling this client may ever request. Dynamic registration
        # is disabled by default (see `gateway/main.py`), but the store still has
        # to round-trip a client when an administrator seeds one.
        self.store.put_client(client_info)
        logger.info("oauth client registered client_id=%s name=%s",
                    client_info.client_id, client_info.client_name)

    # --------------------------------------------------------- authorize
    async def authorize(self, client: OAuthClientInformationFull,
                        params: AuthorizationParams) -> str:
        """Store the request and send the user to the local consent page."""
        requested = params.scopes or list(ALL_SCOPES)
        granted = [scope for scope in requested if scope in ALL_SCOPES]
        if not granted:
            raise AuthorizeError("invalid_scope", "no requested scope is supported")
        request_id = new_secret(16)
        self.store.put_pending(request_id, client.client_id, {
            "scopes": granted,
            "code_challenge": params.code_challenge,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": params.resource,
            "state": params.state,
        }, ttl=PENDING_TTL)
        query = urlencode({"request_id": request_id})
        return f"{self.consent_path}?{query}"

    def pending(self, request_id: str) -> PendingAuthorization | None:
        """Read a pending request without consuming it (for rendering the page)."""
        record = self.store.peek_pending(request_id)
        if not record:
            return None
        client = self.store.get_client(record["client_id"])
        return PendingAuthorization(
            request_id=request_id, client_id=record["client_id"],
            client_name=(client.client_name if client else "") or record["client_id"],
            scopes=record["params"].get("scopes") or [],
            resource=record["params"].get("resource"))

    def approve(self, request_id: str, password: str,
                subject: str = "") -> str:
        """Consume a pending request and mint an authorization code.

        With an access store configured, `subject` names the user being
        authenticated and `password` is theirs; the token's identity — and so
        the role `_role_of` resolves — comes from that account. Without one,
        the admin password is the identity and the subject stays `operator`.

        The identity is resolved *before* the pending request is consumed: a
        bad password raises while the request is still pending, so the consent
        page can re-render the same form instead of making the user restart the
        client flow. `take_pending` is the only consuming call.
        """
        identity = self._authenticate(password, subject)
        record = self.store.take_pending(request_id)
        if not record:
            raise KeyError(request_id)
        params = record["params"]
        code = AuthorizationCode(
            code=new_secret(32),
            client_id=record["client_id"],
            scopes=params["scopes"],
            expires_at=time.time() + CODE_TTL,
            code_challenge=params["code_challenge"],
            redirect_uri=params["redirect_uri"],
            redirect_uri_provided_explicitly=params.get("redirect_uri_provided_explicitly", True),
            resource=params.get("resource"),
            subject=identity,
        )
        self.store.put_code(code)
        query: dict[str, Any] = {"code": code.code}
        if params.get("state") is not None:
            query["state"] = params["state"]
        separator = "&" if "?" in params["redirect_uri"] else "?"
        logger.info("oauth code issued client_id=%s scopes=%s",
                    code.client_id, " ".join(code.scopes))
        return f"{params['redirect_uri']}{separator}{urlencode(query)}"

    def deny(self, request_id: str) -> str | None:
        """Consume a pending request and return the access_denied redirect."""
        record = self.store.take_pending(request_id)
        if not record:
            return None
        params = record["params"]
        query = {"error": "access_denied", "error_description": "the operator denied the request"}
        if params.get("state") is not None:
            query["state"] = params["state"]
        separator = "&" if "?" in params["redirect_uri"] else "?"
        return f"{params['redirect_uri']}{separator}{urlencode(query)}"

    # -------------------------------------------------------------- codes
    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        # Not consumed here: the token handler may reject the exchange (wrong PKCE
        # verifier, redirect mismatch), and a code must stay redeemable exactly
        # once, only on a successful exchange. It is consumed in `exchange_*`.
        record = self.store.peek_code(authorization_code)
        if not record or record.client_id != client.client_id:
            return None
        return record

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        self.store.delete_code(authorization_code.code)
        return self._issue(client.client_id, authorization_code.scopes,
                           resource=authorization_code.resource,
                           subject=authorization_code.subject or "operator")

    # ------------------------------------------------------------ refresh
    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        row = self.store.load_token("oauth_refresh_tokens", refresh_token)
        if not row or row["client_id"] != client.client_id:
            return None
        token = refresh_token_from_row(row)
        token.token = refresh_token
        return token

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        # Rotation: the presented refresh token dies with the exchange.
        self.store.revoke(refresh_token.token)
        return self._issue(client.client_id, scopes or refresh_token.scopes,
                           resource=refresh_token.resource,
                           subject=refresh_token.subject or "operator")

    # ------------------------------------------------------------- access
    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.load_token("oauth_access_tokens", token)
        if not row:
            return None
        access = access_token_from_row(row)
        access.token = token
        return access

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.revoke(token.token)

    # ------------------------------------------------------------ helpers
    def authenticate_operator(self, password: str, subject: str = "") -> str:
        """Verify an operator's credentials and return the token subject.

        Public so the device flow (`/device`) authenticates exactly the way the
        consent page does: one identity model, one place a password is checked.
        Raises `PermissionError` on a bad login.
        """
        return self._authenticate(password, subject)

    def _authenticate(self, password: str, subject: str) -> str:
        """Who this approval is for. Raises `PermissionError` on a bad login."""
        if self._access_store is not None:
            # Bootstrap: with no accounts yet, the admin password still works.
            # Otherwise the very first token could never be issued, because
            # creating a user requires a token.
            if not self._access_store.list_users():
                if not self._admin_password:
                    raise PermissionError(
                        "no users exist and RAG_STORE_ADMIN_PASSWORD is empty; "
                        "create an admin first (POST /v1/users with the dev token)")
                if not hmac.compare_digest(password or "", self._admin_password):
                    raise PermissionError("incorrect administrator password")
                return "operator"
            if not subject:
                raise PermissionError("username is required")
            user = self._access_store.authenticate(subject, password or "")
            if user is None:
                # One message for "no such user" and "wrong password": naming
                # which it was turns the consent page into a user enumeration
                # oracle.
                raise PermissionError("incorrect username or password")
            return user.subject
        if not self._admin_password:
            raise PermissionError(
                "RAG_STORE_ADMIN_PASSWORD is not configured; token issuance is disabled")
        if not hmac.compare_digest(password or "", self._admin_password):
            raise PermissionError("incorrect administrator password")
        return "operator"

    def _issue(self, client_id: str, scopes: list[str], *, resource: str | None,
               subject: str) -> OAuthToken:
        valid = [scope for scope in scopes if scope in ALL_SCOPES]
        if not valid:
            raise TokenError("invalid_scope", "no supported scope was requested")
        access_value = new_secret(32)
        refresh_value = new_secret(32)
        now = time.time()
        self.store.put_token("oauth_access_tokens", access_value, client_id=client_id,
                             subject=subject, scopes=valid, resource=resource or "",
                             expires_at=now + self.access_ttl)
        self.store.put_token("oauth_refresh_tokens", refresh_value, client_id=client_id,
                             subject=subject, scopes=valid, resource=resource or "",
                             expires_at=now + self.refresh_ttl)
        logger.info("oauth tokens issued client_id=%s scopes=%s resource=%s",
                    client_id, " ".join(valid), resource or "-")
        return OAuthToken(access_token=access_value, token_type="Bearer",
                          expires_in=self.access_ttl, scope=" ".join(valid),
                          refresh_token=refresh_value)


def validate_scope_text(scope: str | None) -> list[str]:
    """Split a space-separated scope string, rejecting anything unsupported."""
    requested = [part for part in (scope or "").split() if part]
    unknown = [part for part in requested if part not in ALL_SCOPES]
    if unknown:
        raise InvalidScopeError(f"unsupported scope(s): {', '.join(unknown)}")
    return requested or list(ALL_SCOPES)
