"""Authentication and authorization for MCP tool calls.

Two layers, deliberately separate:

* **Transport auth** (RFC 6750 bearer) — the MCP SDK's `BearerAuthBackend`
  rejects a request without a valid token before any tool runs. `StaticTokenVerifier`
  serves development; the OAuth provider in `rag_store.gateway` serves production.
* **Tool authorization** — this module. Every tool declares the scope it needs;
  `ScopeGuardMiddleware` checks the caller's scopes *before* the handler runs and
  records the denial in metrics. The SDK has no opinion about scopes, so this is
  where "can this token call this tool" is decided.

Tool names are checked against a registry rather than trusted from the request,
so an unknown tool is rejected by the SDK normally and never reaches a handler.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.shared.exceptions import MCPError

from rag_store.sdk import metrics

logger = logging.getLogger(__name__)

SCOPE_READ = "rag:read"
SCOPE_WRITE = "rag:write"
SCOPE_ADMIN = "rag:admin"
ALL_SCOPES = (SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)

# JSON-RPC / MCP error codes used for authorization failures.
ERROR_UNAUTHORIZED = -32001


@dataclass(frozen=True)
class Caller:
    """Who is calling: the principal a tool call is audited against."""

    client_id: str = ""
    subject: str = ""
    scopes: frozenset[str] = field(default_factory=frozenset)

    @property
    def scope_text(self) -> str:
        return " ".join(sorted(self.scopes))

    def has(self, scope: str) -> bool:
        # `rag:admin` implies every scope; everything else is exact.
        return scope in self.scopes or SCOPE_ADMIN in self.scopes


ANONYMOUS = Caller()


def caller_from_token(token: AccessToken | None) -> Caller:
    if token is None:
        return ANONYMOUS
    return Caller(client_id=token.client_id,
                  subject=token.subject or "",
                  scopes=frozenset(token.scopes))


class StaticTokenVerifier(TokenVerifier):
    """Development verifier: one shared token, all scopes.

    Exists so the gateway and the MCP services can run with `RAG_STORE_AUTH_MODE=dev`
    and no OAuth round trip (tests, MCP Inspector, local debugging). It compares
    with `hmac.compare_digest` because a plain `==` leaks timing.
    """

    def __init__(self, token: str, scopes: list[str] | None = None, client_id: str = "dev"):
        import hmac

        self._token = token
        self._scopes = list(scopes or ALL_SCOPES)
        self._client_id = client_id
        self._compare = hmac.compare_digest

    async def verify_token(self, token: str) -> AccessToken | None:
        if not self._token or not self._compare(token, self._token):
            metrics.AUTH_FAILURES.labels(reason="invalid_dev_token").inc()
            return None
        return AccessToken(token="dev", client_id=self._client_id,
                           scopes=list(self._scopes), subject=self._client_id)


def unauthorized(message: str) -> MCPError:
    return MCPError(ERROR_UNAUTHORIZED, message)


class ScopeGuardMiddleware:
    """Reject a `tools/call` whose caller lacks the scope the tool declares.

    Runs before the handler and before argument validation, so a denied call
    never touches Milvus, MinIO or the audit file's payload columns. The caller
    is resolved from the token the transport already verified; with auth enabled
    but no caller (a bug, not a normal state) the call is denied rather than
    allowed.
    """

    server_name: str = "mcp"

    def __init__(self, tool_scopes: Mapping[str, str], server_name: str,
                 allow_anonymous: bool = False):
        self._tool_scopes = dict(tool_scopes)
        self.server_name = server_name
        self._allow_anonymous = allow_anonymous

    def _caller(self) -> Caller:
        caller = caller_from_token(get_access_token())
        if caller is ANONYMOUS and self._allow_anonymous:
            # Development mode: no transport auth is configured.
            return Caller(client_id="dev", subject="dev",
                          scopes=frozenset(ALL_SCOPES))
        return caller

    async def __call__(self, ctx: ServerRequestContext[Any, Any],
                       call_next: CallNext) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)

        params = ctx.params or {}
        tool = str(params.get("name") or "") if isinstance(params, Mapping) else ""
        required = self._tool_scopes.get(tool)
        caller = self._caller()

        if required and not caller.has(required):
            metrics.TOOL_CALLS.labels(server=self.server_name, tool=tool,
                                      status=metrics.STATUS_DENIED).inc()
            metrics.AUTH_FAILURES.labels(reason="insufficient_scope").inc()
            logger.warning("tool denied server=%s tool=%s required=%s have=%s client=%s",
                           self.server_name, tool, required, caller.scope_text, caller.client_id)
            raise unauthorized(
                f"Tool {tool!r} requires scope {required!r}; "
                f"this credential has {caller.scope_text or 'no scopes'}")

        return await call_next(ctx)
