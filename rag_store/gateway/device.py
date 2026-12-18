"""OAuth 2.0 Device Authorization Grant (RFC 8628) for the gateway.

Why this exists
---------------
The authorization-code flow assumes a browser: the client redirects the operator
to `/authorize`, the operator answers a consent page, and the browser carries
the code back to a loopback URI. A service on a server has no browser, so the
only way it could obtain a token was to drive that flow itself — parse the
consent page's HTML for `request_id`, post the form, scrape `code` from a 303
`Location`. That works, but it depends on a form the gateway never promised to
keep stable.

RFC 8628 replaces the implicit contract with a protocol:

1. The client posts `POST /device_authorization` with its `client_id` and scope.
2. The gateway returns a `device_code` (for the client), a `user_code` (for the
   operator to type), a `verification_uri` and a poll `interval`.
3. The operator opens the verification URI, signs in and approves the user code.
4. The client polls `POST /token` with `grant_type=device_code` until it gets a
   token or a terminal error from RFC 8628 §3.5.

Nothing about the identity model changes: the operator still authenticates with
their own account, the token still carries their subject, and the client's
registered scope still caps the request.

The verification page is deliberately reachable over the same TLS listener the
rest of the gateway uses, so the operator can approve from any machine that can
reach the gateway, not only from the host it runs on.
"""
from __future__ import annotations

import logging
import secrets
import time
from html import escape
from typing import Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from rag_store.gateway.consent import _page
from rag_store.gateway.oauth_provider import SimpleOAuthProvider
from rag_store.gateway.store import new_secret
from rag_store.sdk.auth import ALL_SCOPES

logger = logging.getLogger(__name__)

# RFC 8628 §6.1: the user code is short enough to retype. This alphabet omits
# look-alikes (0/O, 1/I/L) because it is read from a terminal and typed on a
# phone more often than it is pasted.
USER_CODE_ALPHABET = "BCDFGHJKMNPQRSTVWXZ23456789"
USER_CODE_LENGTH = 8
DEVICE_CODE_TTL = 900
POLL_INTERVAL = 5

GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"


def _user_code() -> str:
    """Eight characters in two groups: `ABCD-EFGH`."""
    raw = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(USER_CODE_LENGTH))
    return f"{raw[:4]}-{raw[4:]}"


def _normalize_user_code(value: str) -> str:
    """Accept what a human types: lower case, spaces, or a missing dash."""
    compact = "".join(ch for ch in (value or "").upper()
                      if ch.isalnum())
    if len(compact) != USER_CODE_LENGTH:
        return ""
    return f"{compact[:4]}-{compact[4:]}"


class DeviceAuthorization:
    """The two endpoints RFC 8628 adds, bound to one provider's store."""

    GRANT_TYPE = GRANT_TYPE

    def __init__(self, provider: SimpleOAuthProvider, *, base_url: str,
                 verification_path: str = "/device"):
        self.provider = provider
        self.store = provider.store
        self.base_url = base_url.rstrip("/")
        self.verification_path = verification_path

    # -------------------------------------------------------- POST /device_authorization
    async def authorize(self, request: Request) -> JSONResponse:
        form = await request.form()
        client_id = str(form.get("client_id", "")).strip()
        client = self.store.get_client(client_id) if client_id else None
        if client is None:
            # RFC 8628 §3.1 does not define a client-not-found response; the
            # token endpoint's `invalid_client` is the closest standard code and
            # is what a client library already knows how to report.
            return _json_error("invalid_client", "client_id is not registered", 401)
        # The client's registration is the ceiling, the same rule the
        # authorization-code flow applies through `validate_scope`. Asking for
        # nothing grants the registered set, not all scopes: a grant must never
        # hand out more than the client was registered for.
        registered = (client.scope or "").split()
        requested = str(form.get("scope", "")).split()
        scopes = requested or registered
        unknown = [scope for scope in scopes if scope not in ALL_SCOPES]
        if unknown:
            return _json_error("invalid_scope",
                               f"unsupported scope: {' '.join(unknown)}")
        unregistered = [scope for scope in scopes if scope not in registered]
        if unregistered:
            return _json_error(
                "invalid_scope",
                f"client was not registered for: {' '.join(unregistered)}")
        if not scopes:
            return _json_error("invalid_scope", "no supported scope is available")
        resource = str(form.get("resource", "")).strip()

        device_code = new_secret(32)
        user_code = self._unused_user_code()
        expires_at = time.time() + DEVICE_CODE_TTL
        self.store.put_device(device_code, user_code=user_code, client_id=client_id,
                              scopes=scopes, resource=resource,
                              expires_at=expires_at, interval=POLL_INTERVAL)
        logger.info("device authorization issued client_id=%s scopes=%s",
                    client_id, " ".join(scopes))
        return JSONResponse({
            "device_code": device_code,
            "user_code": user_code,
            "verification_uri": self._verification_uri(request),
            "verification_uri_complete":
                f"{self._verification_uri(request)}?user_code={user_code}",
            "expires_in": DEVICE_CODE_TTL,
            "interval": POLL_INTERVAL,
        })

    def _unused_user_code(self) -> str:
        # 28^8 codes with a 15-minute life: a collision is improbable, but a
        # duplicate would let one approval redeem another client's code, so it
        # is checked rather than assumed.
        for _ in range(10):
            candidate = _user_code()
            if self.store.load_device_by_user_code(candidate) is None:
                return candidate
        raise RuntimeError("could not allocate a unique user_code")

    def _verification_uri(self, request: Request) -> str:
        # `base_url` is configuration and wins: the page may be opened from a
        # different host than the one this request arrived on (a container
        # behind a proxy sees its internal address). Falling back to the
        # request means a gateway with no public URL still advertises something
        # the operator can open.
        base = self.base_url or str(request.base_url).rstrip("/")
        return base + self.verification_path

    # -------------------------------------------------------- POST /token (device_code)
    async def redeem(self, device_code: str) -> dict[str, Any] | tuple[int, dict]:
        """One poll from the client. Returns the token document or a 400 body.

        The polling rules are RFC 8628 §3.5: an unapproved code answers
        `authorization_pending`, a denied one `access_denied`, an expired one
        `expired_token`, and polling faster than `interval` answers `slow_down`.
        A terminal error must be reported, not retried silently, or the client
        spins forever.
        """
        record = self.store.load_device(device_code)
        if record is None:
            return 400, {"error": "invalid_grant",
                         "error_description": "device_code does not exist"}
        now = time.time()
        if record["expires_at"] < now:
            return 400, {"error": "expired_token",
                         "error_description": "the device_code has expired"}
        last = record["last_polled_at"]
        if last is not None and now - last < record["interval_secs"]:
            return 400, {"error": "slow_down",
                         "error_description": "poll less often than `interval`"}
        self.store.note_device_poll(device_code)
        if record["denied"]:
            return 400, {"error": "access_denied",
                         "error_description": "the operator denied the request"}
        if not record["approved"]:
            return 400, {"error": "authorization_pending",
                         "error_description": "the operator has not approved yet"}
        consumed = self.store.take_device(device_code)
        if consumed is None:
            # Another poll won the race between the approval check and the
            # delete; exactly one token is issued per device_code.
            return 400, {"error": "invalid_grant",
                         "error_description": "device_code was already used"}
        client = self.store.get_client(consumed["client_id"])
        if client is None:
            return 400, {"error": "invalid_client",
                         "error_description": "the client no longer exists"}
        token = self.provider._issue(
            consumed["client_id"], consumed["scopes"].split(),
            resource=consumed["resource"] or None,
            subject=consumed["subject"] or "operator")
        logger.info("device authorization redeemed client_id=%s",
                    consumed["client_id"])
        return 200, token.model_dump(exclude_none=True)

    # ---------------------------------------------------- GET/POST /device
    async def verification(self, request: Request):
        """The page the operator opens; GET renders, POST approves or denies."""
        if request.method == "GET":
            return self._render(request.query_params.get("user_code", ""), request)
        form = await request.form()
        code = _normalize_user_code(str(form.get("user_code", "")))
        decision = str(form.get("decision", ""))
        if not code:
            return self._render("", request, notice="Enter the code shown by the client",
                                status=400)
        if decision == "deny":
            return self._render(code, request,
                                notice="The request was denied." if self.store.deny_device(code)
                                else "That code is unknown or has expired.", status=200)
        if decision != "approve":
            return self._render(code, request, notice="Unknown decision.", status=400)
        try:
            subject = self.provider.authenticate_operator(
                str(form.get("password", "")), str(form.get("username", "")))
        except PermissionError as exc:
            return self._render(code, request, notice=str(exc), status=403)
        approved = self.store.approve_device(code, subject)
        if approved is None:
            return self._render(code, request,
                                notice="That code is unknown, expired or already used.",
                                status=404)
        logger.info("device authorization approved user_code=%s subject=%s",
                    code, subject)
        return self._render(code, request, approved=True)

    def _render(self, user_code: str, request: Request, *, notice: str = "",
                status: int = 200, approved: bool = False) -> HTMLResponse:
        provider = self.provider
        access_store = getattr(provider, "_access_store", None)
        has_users = bool(access_store.list_users()) if access_store is not None else False
        if has_users:
            identity = (
                '<label for="username">Username</label>\n'
                '  <input id="username" type="text" name="username" '
                'autocomplete="username" required>\n'
                '  <label for="password">Password</label>\n'
                '  <input id="password" type="password" name="password" '
                'autocomplete="current-password" required>')
        else:
            identity = (
                '<label for="password">Administrator password</label>\n'
                '  <input id="password" type="password" name="password" '
                'autocomplete="current-password" required>')
        if approved:
            body = ('<div class="notice"><p>Approved. The client can now collect '
                    'its token; you may close this page.</p></div>')
            return _page("Device authorized", body)
        body = f"""
<dl>
  <dt>Client</dt><dd>Device authorization request</dd>
</dl>
<form method="post" action="{escape(self.verification_path)}">
  <label for="user_code">Code shown by the client</label>
  <input id="user_code" type="text" name="user_code" value="{escape(user_code)}"
         autocomplete="one-time-code" required autofocus>
  {identity}
  <div class="actions">
    <button type="submit" name="decision" value="approve" class="primary">Approve</button>
    <button type="submit" name="decision" value="deny">Deny</button>
  </div>
</form>"""
        if notice:
            body = f'<div class="notice"><p>{escape(notice)}</p></div>' + body
        response = _page("Authorize a device", body)
        response.status_code = status
        return response


def _json_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description},
                        status_code=status,
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

