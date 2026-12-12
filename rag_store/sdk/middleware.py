"""Instrumentation middleware: latency, status counts and the audit trail.

Wraps every inbound message but only acts on `tools/call` — that is the unit
operators care about. Status is classified by *how* the call ended:

    ok      handler returned normally
    error   anticipated failure (`ToolError`, a non-auth `MCPError`, bad input)
    denied  authorization failure (`-32001`) raised by `ScopeGuardMiddleware`
    crash   unexpected exception, re-raised so the SDK reports it as a crash

Order matters: this middleware is registered outermost, so it also observes
calls that `ScopeGuardMiddleware` rejects before any handler runs.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.auth.provider import AccessToken
from mcp.shared.exceptions import MCPError

from rag_store.sdk import metrics
from rag_store.sdk.audit import AuditLog
from rag_store.sdk.auth import ERROR_UNAUTHORIZED, Caller, caller_from_token

logger = logging.getLogger(__name__)


class AuditMiddleware:
    def __init__(self, server_name: str, audit: AuditLog):
        self.server_name = server_name
        self.audit = audit

    async def __call__(self, ctx: ServerRequestContext[Any, Any],
                       call_next: CallNext) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)

        params = ctx.params if isinstance(ctx.params, dict) else {}
        tool = str(params.get("name") or "")
        arguments = params.get("arguments")
        caller: Caller = caller_from_token(_token(ctx))

        started = time.perf_counter()
        status, error = metrics.STATUS_OK, ""
        bytes_out = 0
        try:
            result: HandlerResult = await call_next(ctx)
            # Measured before returning: the size of what the caller receives is
            # the only answer to "how much did this call cost to serve".
            bytes_out = _size(result)
            # The SDK converts an anticipated `ToolError` into a successful
            # result carrying `is_error=True` rather than raising, so the
            # failure has to be read off the result itself.
            if _is_error(result):
                status = metrics.STATUS_ERROR
                error = _result_text(result)
            return result
        except ToolError as exc:
            status, error = metrics.STATUS_ERROR, str(exc)
            raise
        except MCPError as exc:
            denied = exc.code == ERROR_UNAUTHORIZED
            status = metrics.STATUS_DENIED if denied else metrics.STATUS_ERROR
            error = exc.message
            raise
        except Exception as exc:
            status, error = metrics.STATUS_CRASH, f"{type(exc).__name__}: {exc}"
            raise
        finally:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            metrics.TOOL_CALLS.labels(server=self.server_name, tool=tool, status=status).inc()
            metrics.TOOL_LATENCY.labels(server=self.server_name, tool=tool).observe(elapsed_ms / 1000)
            self.audit.record(
                server=self.server_name, tool=tool, status=status,
                latency_ms=elapsed_ms,
                request_id=str(ctx.request_id) if ctx.request_id is not None else "",
                client_id=caller.client_id, subject=caller.subject,
                scope=caller.scope_text, target=_target(arguments),
                bytes_in=_size(arguments), bytes_out=bytes_out, error=error)


def _is_error(result: Any) -> bool:
    """Error flag from either a model or the plain dict the dispatcher passes.

    Middleware sits below result sealing, so it sees the wire-shaped dict
    (`isError`) rather than a `CallToolResult`.
    """
    if isinstance(result, dict):
        return bool(result.get("isError"))
    return bool(getattr(result, "is_error", False))


def _result_text(result: Any) -> str:
    """First text block of an error result, for the audit trail."""
    content = result.get("content") if isinstance(result, dict) else getattr(result, "content", None)
    for block in content or ():
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
        if text:
            return str(text)[:2000]
    return ""


def _token(ctx: ServerRequestContext[Any, Any]) -> AccessToken | None:
    """The verified token: contextvar first, then the ASGI scope it was set from."""
    token = get_access_token()
    if token is not None:
        return token
    scope = getattr(ctx.request, "scope", None)
    user = scope.get("user") if isinstance(scope, dict) else None
    return getattr(user, "access_token", None)


def _target(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    for key in ("collection", "bucket", "key", "prefix", "document_id"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return f"{key}={value}"[:512]
    return ""


def _size(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8", "ignore"))
    if isinstance(value, dict):
        return sum(_size(v) for v in value.values()) + len(value)
    if isinstance(value, (list, tuple)):
        return sum(_size(v) for v in value)
    return len(str(value))
