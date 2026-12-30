"""REST/JSON surface: the primary protocol of this gateway.

A RAG application talks to `/v1` with an HTTP client and an OpenAPI document.
The MCP mounts are a compatibility adapter over the same three backends
(vector, object, graph), not a second implementation: every handler here calls
the store directly, never through JSON-RPC, so a change in storage behaviour
lands on both surfaces at once and they cannot drift.

Design rules this module keeps:

* **One implementation.** Handlers call `VectorStore` / `ObjectStore` /
  `GraphStore` directly. The MCP tools wrap the same methods.
* **Same contracts.** Responses are the pydantic models from `rag_store.vector`,
  `rag_store.object` and `rag_store.graph`, serialised as-is, so a client can
  generate types from `<base>/v1/openapi.json` and get what the tools return.
* **Same auth.** A bearer token verified by the gateway's OAuth store (or the
  dev token) carries `rag:read` / `rag:write`; each route declares the scope it
  needs and `ScopeGuard` enforces it before the handler runs.
* **Same vectors-on-the-wire.** Vectors are little-endian float32, base64, in
  the element named `vectors` / `query_vector`, matching `chunks_upsert` and
  `chunks_search`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from rag_store.graph import contracts as graph_contracts
from rag_store.object import contracts as object_contracts
from rag_store.object.service import (BucketNotFound, ObjectNotFound, ObjectStoreError,
                                      ObjectTooLarge)
from rag_store.sdk import metrics, validation
from rag_store.sdk.audit import AuditLog
from rag_store.gateway.access import (RESOURCE_BUCKET, RESOURCE_MILVUS_DB,
                                     RESOURCE_NEO4J_DB, ROLE_ADMIN,
                                     ROLE_MEMBER)
from rag_store.sdk.auth import (ALL_SCOPES, SCOPE_ADMIN, SCOPE_READ, SCOPE_WRITE, Caller,
                                 ERROR_UNAUTHORIZED, caller_from_token)
from rag_store.sdk.settings import (Settings, load_settings,
                                    normalize_milvus_database)
from rag_store.vector import contracts as vector_contracts
from rag_store.vector.service import (CollectionNotFound, VectorStore,
                                      VectorStoreError)

SERVER_VECTOR = "vector"
SERVER_OBJECT = "object"
SERVER_GRAPH = "graph"


# ------------------------------------------------------------------ requests
class StrictRequest(BaseModel):
    """A request body that rejects unknown fields instead of ignoring them.

    `extra="forbid"` is the difference between "your parameter was wrong" and
    "your parameter silently disappeared": with pydantic's default `ignore`, a
    write carrying `entity_name` returned 200 and stored nothing the caller
    asked for, and a search carrying `radius` returned results that ignored it.
    Both are unactionable from the client side, so the request is refused with
    a `422` naming the field.
    """

    model_config = ConfigDict(extra="forbid")


class CollectionCreate(StrictRequest):
    collection: str = Field(description="Collection name; letters, digits, underscore")
    dimension: int = Field(description="Embedding dimension; must match the vectors")


class ChunksSearchRequest(StrictRequest):
    collection: str
    query_vector: str = Field(
        description="Base64 little-endian float32, one embedding of the query text")
    top_k: int = Field(default=5, ge=1,
                       description="Number of hits; the ceiling is "
                                   "RAG_STORE_MAX_TOP_K (default 200)")
    filter: str | None = Field(
        default=None, description="Milvus boolean expression, e.g. doc_id == \"abc\"")
    radius: float | None = Field(
        default=None, ge=0.0, le=1.0,
        description="Minimum COSINE similarity to keep a hit; LightRAG's "
                    "`vector_search(..., radius=...)` maps here")


class ChunksWriteRequest(StrictRequest):
    collection: str = Field(description="Must equal the collection in the path")
    chunks: list[str] = Field(min_length=1)
    vectors: list[str] = Field(min_length=1, description="One base64 float32 blob per chunk")
    title: str = ""
    url: str = ""
    doc_name: str = ""
    embedding_model: str = ""
    page: int | None = None
    section: str | None = None
    pages: list[int | None] | None = Field(
        default=None, description="Per-chunk page; takes precedence over `page`")
    sections: list[str | None] | None = Field(
        default=None, description="Per-chunk heading; takes precedence over `section`")
    replace: bool = False


class ObjectPutRequest(StrictRequest):
    data: str = Field(description="Base64 body")
    content_type: str = "application/octet-stream"


class PresignRequest(StrictRequest):
    method: Literal["GET", "PUT"] = "GET"
    expires_in: int | None = None


class BucketCreate(StrictRequest):
    bucket: str | None = Field(default=None, description="Defaults to MINIO_BUCKET")


class BackfillRequest(StrictRequest):
    document_id: str
    items: list[dict] = Field(min_length=1,
                              description="One {chunk_id, title?, url?, page?, section?}")


class GraphNodesWrite(StrictRequest):
    nodes: list[dict] = Field(min_length=1)


class GraphEdgesWrite(StrictRequest):
    edges: list[dict] = Field(min_length=1)


class AuditEntry(BaseModel):
    """One audited call. Deliberately excludes `detail`: it may hold caller data."""

    id: int
    created_at: str
    request_id: str = ""
    server: str = ""
    tool: str = ""
    client_id: str = ""
    subject: str = ""
    scope: str = ""
    target: str = ""
    status: str = ""
    latency_ms: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    error: str = ""


class UserCreate(StrictRequest):
    subject: str = Field(min_length=1, max_length=128)
    role: Literal["admin", "member"] = "member"
    display_name: str = ""
    password: str | None = Field(default=None, max_length=256)
    enabled: bool = True


class UserOut(BaseModel):
    subject: str
    display_name: str = ""
    role: str
    enabled: bool = True


class UserPage(BaseModel):
    count: int = 0
    users: list[UserOut] = Field(default_factory=list)


class GrantOut(BaseModel):
    resource: str
    name: str
    write: bool = False


class CallerIdentity(BaseModel):
    """Who the caller is and what it may reach.

    Readable with `rag:read`, unlike `/v1/users` which needs `rag:admin`: a
    client that cannot list every user still has to find out *why* a request
    was refused, and "ask your administrator" is not an answer a program can
    act on.
    """

    subject: str = ""
    client_id: str = ""
    scopes: list[str] = Field(default_factory=list)
    role: str
    enabled: bool = True
    grants: list[GrantOut] = Field(default_factory=list)


class GrantPut(StrictRequest):
    resource: Literal["milvus_database", "neo4j_database", "bucket"]
    name: str = Field(min_length=1, max_length=255)
    write: bool = False


class GrantOut(BaseModel):
    resource: str
    name: str
    write: bool = False


class GrantPage(BaseModel):
    subject: str
    count: int = 0
    grants: list[GrantOut] = Field(default_factory=list)


class QuotaPut(StrictRequest):
    window_secs: int = Field(default=3600, ge=1, le=31_536_000)
    max_calls: int = Field(default=200, ge=0, le=1_000_000)


class QuotaOut(BaseModel):
    subject: str
    window_secs: int = 3600
    max_calls: int = 200
    explicit: bool = False
    used: int = 0


class ClientCreate(StrictRequest):
    """An OAuth client an administrator seeds. Dynamic registration stays off."""

    client_id: str = Field(min_length=1, max_length=128)
    client_name: str = ""
    redirect_uris: list[str] = Field(min_length=1)
    scopes: list[str] = Field(default_factory=list)


class ClientOut(BaseModel):
    client_id: str
    client_name: str = ""
    redirect_uris: list[str] = Field(default_factory=list)
    scopes: list[str] = Field(default_factory=list)


class ClientPage(BaseModel):
    count: int
    clients: list[ClientOut]


class ClientDeleted(BaseModel):
    client_id: str
    deleted: bool = True


class DeletedOut(BaseModel):
    subject: str
    deleted: bool = True


class GrantRemoved(BaseModel):
    subject: str
    resource: str
    name: str
    removed: bool = True


class QuotaRemoved(BaseModel):
    subject: str
    quota_removed: bool = True


class AuditPage(BaseModel):
    count: int = 0
    entries: list[AuditEntry] = Field(default_factory=list)


# ----------------------------------------------------------------- responses
class RestHealth(BaseModel):
    status: Literal["connected", "error"]
    gateway: str
    version: str
    auth_mode: str
    rest_base: str
    vector: dict[str, Any] = Field(default_factory=dict)
    object: dict[str, Any] = Field(default_factory=dict)
    graph: dict[str, Any] = Field(default_factory=dict)


class ErrorBody(BaseModel):
    error: str
    message: str
    detail: Any = None


class RestError(Exception):
    """A failure with an HTTP status — the REST mirror of an MCP `ToolError`."""

    def __init__(self, status: int, error: str, message: str, detail: Any = None):
        super().__init__(message)
        self.status, self.error, self.message, self.detail = status, error, message, detail


# --------------------------------------------------------------------- deps
@dataclass
class RestContext:
    """What every handler is given: the configured settings and the audit log."""

    settings: Settings
    audit: AuditLog
    vector: VectorStore
    objects: Any  # ObjectStore, imported lazily to keep startup cheap
    graph: Any    # GraphStore, same reason
    # Access control is optional so the many existing tests can build a context
    # without one; `None` means "single-user deployment", where every caller is
    # the configured owner. `rest_context()` always supplies a real store.
    access: Any = None
    policies: Any = None
    limiter: Any = None


def _http_date(value: str) -> str:
    """An ISO-8601 timestamp as the RFC 9110 `Last-Modified` form.

    Falls back to the value verbatim: a backend reporting an unexpected format
    should cost a header, not the whole request.
    """
    from datetime import datetime, timezone

    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def _json(model: BaseModel, status: int = 200) -> JSONResponse:
    return JSONResponse(model.model_dump(mode="json"), status_code=status)


def _error(status: int, error: str, message: str, detail: Any = None) -> JSONResponse:
    return JSONResponse(ErrorBody(error=error, message=message, detail=detail).model_dump(),
                        status_code=status)


def _caller(request: Request) -> Caller:
    user = request.scope.get("user")
    return caller_from_token(getattr(user, "access_token", None))


def _require(caller: Caller, scope: str) -> None:
    if not caller.has(scope):
        metrics.AUTH_FAILURES.labels(reason="insufficient_scope").inc()
        raise RestError(403, "insufficient_scope",
                        f"this credential has {caller.scope_text or 'no scopes'}; "
                        f"{scope} is required")


# ----------------------------------------------------------- authorization
def _role_of(ctx: RestContext, caller: Caller) -> str:
    """The caller's role; the dev token is the owner in `dev` mode.

    A gateway with no `access` store is a single-user deployment: the one token
    is the owner. Making that explicit here keeps every handler free of
    `if access is None` branches.

    The static dev token must be the owner in `dev` mode too. Its subject is
    `"dev"`, which is not a row in `users`, so resolving it like any other
    caller made it a `member` — and a member needs an explicit grant for every
    database and bucket. The result was that the one credential `dev` mode
    exists to hand out could not read any backend, and the bootstrap path
    (create the first accounts with the dev token) worked only for `/v1/users`.
    `dev` is documented as "all scopes, the deployment owner"; this matches it.

    This is not a hole for `oauth`: the dev verifier is only installed when
    `auth_mode` is `dev`, so no oauth caller can reach this branch.
    """
    if ctx.access is None:
        return ROLE_ADMIN
    if ctx.settings.auth_mode.lower() == "dev":
        # Only a caller the dev verifier authenticated has a subject here at
        # all; an oauth token cannot be presented in dev mode.
        return ROLE_ADMIN
    user = ctx.access.get_user(caller.subject) if caller.subject else None
    if user is None or not user.enabled:
        # An unknown or disabled subject is *not* an admin. Defaulting the other
        # way would invert the whole model the moment a token outlives its user.
        return ROLE_MEMBER
    return user.role


def _is_admin(ctx: RestContext, caller: Caller) -> bool:
    return _role_of(ctx, caller) == ROLE_ADMIN


def _require_enabled(ctx: RestContext, caller: Caller) -> None:
    """Refuse an account that was disabled or deleted after its token was issued.

    `_role_of` already demotes a disabled subject to member, but "member" is not
    "forbidden": a member with a grant kept reading the resource until the
    token expired, so disabling an account only stopped the *next* login. A
    token outliving its account is the normal case (a leaked token is why the
    account is disabled), so the check has to run on every request.

    The dev token is the deployment owner and has no `users` row; `_is_admin`
    is true for it, so it is never refused here.
    """
    if ctx.access is None or not caller.subject or _is_admin(ctx, caller):
        return
    user = ctx.access.get_user(caller.subject)
    if user is not None and user.enabled:
        return
    metrics.AUTH_FAILURES.labels(reason="account_disabled").inc()
    state = "disabled" if user is not None else "unknown"
    raise RestError(
        403, "insufficient_scope",
        f"account {caller.subject!r} is {state}; its token can no longer be used",
        detail={"subject": caller.subject, "enabled": False})


def _milvus_default(settings: Settings) -> str:
    """The default database, spelled the way the backend opens it.

    The configured name (`apptest-database`) is normalized by Milvus to
    `apptest_database`. A grant for the *configured* spelling would therefore
    never match, so a member would be refused the gateway's own default
    database. `StorageEndpoints.milvus_database` is the single normalizer.
    """
    raw = (settings.milvus_database or "").strip()
    return normalize_milvus_database(raw) or "default"


def _authorize(ctx: RestContext, caller: Caller, resource: str, name: str,
               *, write: bool, explicit: bool = True) -> None:
    """Refuse a resource the caller was not granted.

    Admins reach everything. A member must have an explicit grant for this
    exact name; a missing grant is a 403 and not a fallback to the default
    resource, because "I forgot the parameter" must not silently land in
    somebody else's data.

    `explicit` says whether the caller named the resource or the request fell
    back to the configured default. A member who named nothing gets 400 ("say
    which"), not 403 ("that one is not yours"): the former is a caller mistake
    the message can correct, the latter points at a grant that is not the
    problem. The distinction has to be passed in, because by the time
    `_requested_name` has run the name is always filled.
    """
    if _is_admin(ctx, caller):
        return
    if not name:
        raise RestError(400, "invalid_request",
                        f"{resource} is required for a member credential")
    if ctx.access is None:  # defensive: `_role_of` already returned admin
        return
    if not ctx.access.can_access(caller.subject, resource, name, write=write):
        metrics.AUTH_FAILURES.labels(reason="resource_not_granted").inc()
        # An omission that resolved to a resource the member does not hold is a
        # missing parameter, not a denied one: a grant for the default would
        # have let the call through, so the caller's next step is "name the
        # resource", and saying "no access to <default>" sends them looking for
        # a grant that is not the problem. A named resource keeps the 403.
        if not explicit:
            raise RestError(
                400, "invalid_request",
                f"{resource} is required for a member credential: the default "
                f"({name!r}) is not granted to this account. Name one with "
                f"?{'bucket' if resource == RESOURCE_BUCKET else 'database'}=",
                detail={"resource": resource, "default": name})
        raise RestError(
            403, "insufficient_scope",
            f"this credential has no {'write' if write else 'read'} access to "
            f"{resource} {name!r}",
            detail={"resource": resource, "name": name, "write": write})


def _requested_name(request: Request, resource: str,
                    settings: Settings) -> str:
    """Which resource instance this request targets.

    Admins may omit it and get the configured default. Members must name one:
    see `_authorize`, which rejects an empty name for a member.

    A Milvus name is normalized here, before either the grant check or the
    store sees it. Passing `?database=apptest-database` would otherwise be
    authorized under one spelling and opened under another (Milvus rewrites
    `-` to `_`), so a grant could match the check but not the connection.
    """
    raw = request.query_params.get("database") if resource != RESOURCE_BUCKET \
        else request.query_params.get("bucket")
    if resource == RESOURCE_MILVUS_DB:
        return normalize_milvus_database(raw) if raw else _milvus_default(settings)
    if raw:
        return raw
    if resource == RESOURCE_BUCKET:
        return settings.minio_bucket
    if resource == RESOURCE_NEO4J_DB:
        return settings.neo4j_database
    return ""


def _reject_unknown_query_params(request: Request, allowed: set[str],
                                 route: str) -> None:
    """Refuse a query parameter the route does not define.

    The write side already rejects unknown body fields with a message that
    names them, because a caller that sends `entity_name` and gets 200 assumes
    it was stored. A read side that silently ignores `order=degree` commits the
    same error one step earlier: the caller sees results and assumes the order
    took effect. `?…&foo=bar` therefore answers 422 rather than pretending.

    `allowed` is the route's own parameter list, so a route that grows a
    parameter must add it here — a deliberate second place, like the API
    document.
    """
    unknown = sorted(set(request.query_params.keys()) - allowed)
    if unknown:
        raise RestError(
            422, "invalid_request",
            f"unknown query parameter(s): {', '.join(unknown)}. {route} accepts "
            f"{', '.join(sorted(allowed)) or 'no query parameters'}.",
            detail={"unknown": unknown, "allowed": sorted(allowed)})


def _requested_workspace(request: Request) -> str | None:
    """The graph workspace this request names, or `None` for the configured one.

    An empty value is the default too: `?workspace=` on a form-built URL must
    not become a label named "".
    """
    raw = request.query_params.get("workspace", "")
    return raw.strip() or None


def _apply_presentation(ctx: RestContext, caller: Caller, response: Response,
                        resource: str | None) -> Response:
    """Hide fields and redact words in a JSON body.

    Done here rather than in `_json()` because that helper has no caller and no
    context. Rewriting the body means reading it back: every response in this
    surface is small (the large ones are presigned downloads that never reach
    here), so the copy is cheaper than threading a policy object through every
    handler.
    """
    if ctx.policies is None or resource is None:
        return response
    body = getattr(response, "body", None)
    if not isinstance(body, (bytes, bytearray)) or not body:
        return response
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return response
    if not isinstance(payload, (dict, list)):
        return response
    policy = ctx.policies.policy_for(_role_of(ctx, caller))
    projected = policy.redact(policy.project(payload, resource))
    if projected == payload:
        return response
    response.body = json.dumps(projected, ensure_ascii=False).encode("utf-8")
    response.headers["content-length"] = str(len(response.body))
    return response


def _check_rate(ctx: RestContext, caller: Caller) -> None:
    """Enforce the caller's quota, if any.

    Admin is exempt unless a quota row exists for it: an operator debugging an
    outage should not be locked out by their own limiter, but an operator who
    configured one for themselves means it.
    """
    if ctx.access is None or ctx.limiter is None or not caller.subject:
        return
    window, limit = ctx.access.quota(caller.subject)
    if limit <= 0:
        return
    if _is_admin(ctx, caller) and not ctx.access.has_quota_row(caller.subject):
        return
    decision = ctx.limiter.hit(caller.subject, window_secs=window, max_calls=limit)
    if decision.allowed:
        return
    metrics.AUTH_FAILURES.labels(reason="rate_limited").inc()
    raise RestError(
        429, "too_many_requests",
        f"rate limit exceeded: {decision.used} calls in a {window}s window "
        f"(limit {decision.limit})",
        detail={"limit": decision.limit, "window_secs": window,
                "used": decision.used, "reset_at": decision.reset_at,
                "retry_after": decision.retry_after})


def _reject_bucket_shaped_key(key: str, method: str) -> None:
    """Refuse to treat `/v1/objects/buckets/<name>` as an object key.

    `DELETE /v1/objects/buckets/mybucket` looks like a bucket delete and was
    answered as a *successful key delete* of the literal key `buckets/mybucket`
    — reporting `removed: 1` for an object that usually does not exist. The
    caller walked away believing a bucket was gone. Buckets are managed by
    `POST /v1/objects/buckets`; there is no bucket-delete route, so say that
    instead of silently doing something else.
    """
    if key == "buckets" or key.startswith("buckets/"):
        raise RestError(
            400, "invalid_request",
            f"{method} /v1/objects/buckets/<name> is not a bucket operation; "
            "that path is the bucket-management namespace. No bucket-delete "
            "route exists — delete the keys instead (DELETE /v1/objects?prefix=).",
            detail={"path": "/v1/objects/buckets", "key": key})


async def _has_body(request: Request) -> bool:
    """True when the request carries a body; lets a POST body be optional."""
    body = await request.body()
    # Cached so the audit row can report it without re-reading the stream.
    request.scope["_body_bytes"] = body
    return bool(body.strip())


def _request_size(request: Request) -> int:
    """The request body size, from the header rather than the stream.

    Reading `request.body()` here would consume a stream a handler may not have
    touched yet; `Content-Length` is what the caller actually sent, which is the
    number the audit row is meant to record.
    """
    raw = request.headers.get("content-length")
    if raw and raw.isdigit():
        return int(raw)
    cached = request.scope.get("_body_bytes")
    return len(cached) if isinstance(cached, (bytes, bytearray)) else 0


def _response_size(response: Response | None) -> int:
    """The wire size of a response, or 0 when it is not knowable.

    A streaming response has no `body` until it is consumed, and a presigned
    download never crosses the gateway at all — 0 is the honest answer there,
    not a bug.
    """
    if response is None:
        return 0
    body = getattr(response, "body", None)
    return len(body) if isinstance(body, (bytes, bytearray)) else 0


async def _body(request: Request, model: type[BaseModel]) -> BaseModel:
    try:
        raw = await request.json()
    except Exception as exc:
        raise RestError(400, "invalid_request", f"body is not valid JSON: {exc}") from exc
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        # Field names and reasons only: the rejected values are the caller's data
        # and may be document text.
        unknown = [str(err.get("loc", ("",))[0]) for err in exc.errors()
                   if err.get("type") == "extra_forbidden"]
        if unknown:
            # Name it explicitly. "validation failed" sent callers hunting for a
            # type error when the real problem was a field the API does not
            # accept; saying so is the whole point of `extra="forbid"`.
            raise RestError(
                422, "invalid_request",
                f"unknown field(s): {', '.join(unknown)}. The API rejects "
                "fields it does not define instead of silently ignoring them.",
                detail=str(exc)[:2000]) from exc
        raise RestError(422, "invalid_request", "request body failed validation",
                        detail=str(exc)[:2000]) from exc
    except Exception as exc:
        raise RestError(422, "invalid_request", "request body failed validation",
                        detail=str(exc)[:2000]) from exc


def _audit(ctx: RestContext, request: Request, *, server: str, tool: str,
           status: str, started: float, target: str = "", error: str = "",
           response: Response | None = None) -> None:
    import time

    caller = _caller(request)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    metrics.TOOL_CALLS.labels(server=server, tool=tool, status=status).inc()
    metrics.TOOL_LATENCY.labels(server=server, tool=tool).observe(elapsed_ms / 1000)
    ctx.audit.record(server=server, tool=tool, status=status, latency_ms=elapsed_ms,
                     request_id=request.headers.get("x-request-id", ""),
                     client_id=caller.client_id, subject=caller.subject,
                     scope=caller.scope_text, target=target, error=error,
                     bytes_in=_request_size(request),
                     bytes_out=_response_size(response))


def _route(path: str, methods: list[str], scope: str, server: str, tool: str,
           handler: Callable[[Request, RestContext, Caller], Awaitable[Response]],
           resource: str | None = None, allow_disabled: bool = False) -> Route:
    """Wrap a handler with auth, error mapping, metrics and the audit trail.

    Doing it here rather than in each handler is what keeps the REST surface
    auditable to the same standard as the MCP one.

    `resource` names the database/bucket kind this route operates on. When set,
    the resource-level grant is checked here — *before* the handler, so no
    code path can reach a backend without passing the gate. Routes that span
    resources (the health listing) pass `None` and filter in the handler.

    `allow_disabled` keeps `/v1/me` reachable for a disabled account: it is how
    a client learns the account was disabled (`enabled: false`), and refusing
    it would leave the answer to "why did every call start failing?" available
    only from an administrator.
    """

    async def endpoint(request: Request) -> Response:
        import time

        from rag_store.sdk import logging_setup

        # Scope the caller's request id onto this request's log records, so a
        # store's "Milvus vectors written" line can be joined to the access
        # line for the same call. Empty when the caller sent none, and the
        # field is then omitted rather than logged as an empty string.
        logging_setup.bind_request_id(request.headers.get("x-request-id", ""))
        started = time.perf_counter()
        ctx: RestContext = request.app.state.rest
        caller = _caller(request)
        target = request.path_params.get("key") or request.path_params.get("document_id") or ""
        status, error = metrics.STATUS_OK, ""
        try:
            _require(caller, scope)
            if not allow_disabled:
                _require_enabled(ctx, caller)
            _check_rate(ctx, caller)
            if resource is not None:
                # Whether the caller named the resource decides 400 vs 403 for a
                # member; `_requested_name` fills in the default, so the answer
                # has to be read from the request before that happens.
                named = bool(request.query_params.get(
                    "bucket" if resource == RESOURCE_BUCKET else "database"))
                name = _requested_name(request, resource, ctx.settings)
                _authorize(ctx, caller, resource, name, explicit=named,
                           write=request.method not in ("GET", "HEAD"))
            response = await handler(request, ctx, caller)
        except RestError as exc:
            status = (metrics.STATUS_DENIED if exc.status == 403
                      else metrics.STATUS_ERROR)
            error = exc.message
            response = _error(exc.status, exc.error, exc.message, exc.detail)
            # A 429 is only actionable with a wait time; RFC 9110 requires the
            # header, and a client that has to guess backs off badly.
            if exc.status == 429:
                retry = (exc.detail or {}).get("retry_after")
                if retry:
                    response.headers["Retry-After"] = str(int(retry))
        except (CollectionNotFound, ObjectNotFound, BucketNotFound) as exc:
            status, error = metrics.STATUS_ERROR, str(exc)
            response = _error(404, "not_found", str(exc))
        except ObjectTooLarge as exc:
            status, error = metrics.STATUS_ERROR, str(exc)
            response = _error(413, "payload_too_large", str(exc),
                              detail={"size": exc.size, "max_inline_bytes": exc.max_bytes,
                                      "presign_endpoint":
                                          f"/v1/objects/{exc.key}/presign"})
        except (VectorStoreError, validation.ValidationFailure,
                ObjectStoreError, ValueError) as exc:
            status, error = metrics.STATUS_ERROR, str(exc)
            response = _error(422, "invalid_request", str(exc))
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            status, error = metrics.STATUS_CRASH, f"{type(exc).__name__}: {exc}"
            response = _error(502, "upstream_error", f"{type(exc).__name__}: {exc}")
        # Presentation is applied last, to the finished body: an error body is
        # projected too, so a member never learns a field name from a 200 it was
        # not going to receive. Only a JSON object can be projected; a 204 or a
        # streaming response passes through untouched.
        response = _apply_presentation(ctx, caller, response, resource)
        # Audited once, after the response exists: the error branches used to
        # log before building one, so `bytes_out` could never be known.
        _audit(ctx, request, server=server, tool=tool, status=status,
               started=started, target=target, error=error, response=response)
        response.headers["x-request-id"] = request.headers.get("x-request-id", "")
        return response

    return Route(path, endpoint, methods=methods)


# ------------------------------------------------------------------ handlers
async def health(request: Request, ctx: RestContext, _caller: Caller) -> Response:
    """Every configured backend, each reported independently.

    Overall `status` is `connected` only when all of them are: a caller that
    gets `connected` can assume no backend is silently down, and a partial
    failure still names which one it was.
    """
    vector = ctx.vector.health()
    objects = ctx.objects.health()
    graph = ctx.graph.health()
    connected = all(part.get("status") == "connected"
                    for part in (vector, objects, graph))
    return _json(RestHealth(
        status="connected" if connected else "error",
        gateway="rag-store", version=ctx.settings.service_version,
        auth_mode=ctx.settings.auth_mode, rest_base=ctx.settings.rest_base_url,
        vector=vector, object=objects, graph=graph))


# ------------------------------------------------------------------- routes
def routes(settings: Settings | None = None) -> list[Route]:
    """The `/v1` REST surface. Mounted under `/v1` by the gateway."""
    settings = settings or load_settings()
    ctx = rest_context(settings)

    def vector_routes() -> list[Route]:
        async def collections(request, c, caller) -> Response:
            database = _requested_name(request, RESOURCE_MILVUS_DB, c.settings)
            client = c.vector.client(database=database, timeout=10)
            payload = c.vector.list_collections(client, database)
            return _json(vector_contracts.CollectionList.model_validate(payload))

        async def create_collection(request, c, caller) -> Response:
            body: CollectionCreate = await _body(request, CollectionCreate)
            name = validation.collection_name(body.collection)
            if body.dimension < 1 or body.dimension > 65536:
                raise RestError(422, "invalid_request", "dimension must be between 1 and 65536")
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=20)
            payload = c.vector.ensure_collection(client, name, body.dimension)
            return _json(vector_contracts.EnsureCollectionResult.model_validate(payload),
                         status=201 if payload.get("created") else 200)

        async def describe(request, c, caller) -> Response:
            name = validation.collection_name(request.path_params["collection"])
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=10)
            payload = c.vector.describe(client, name)
            return _json(vector_contracts.CollectionInfo.model_validate(payload))

        async def drop_collection(request, c, caller) -> Response:
            name = validation.collection_name(request.path_params["collection"])
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=20)
            payload = c.vector.drop_collection(client, name)
            return _json(vector_contracts.DropCollectionResult.model_validate(payload))

        async def search(request, c, caller) -> Response:
            body: ChunksSearchRequest = await _body(request, ChunksSearchRequest)
            name = validation.collection_name(body.collection)
            distance = validation.bounded_top_k(body.top_k,
                                                maximum=c.settings.max_top_k)
            vector = validation.decode_query_vector(body.query_vector)
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=15)
            chunks = c.vector.search(client, collection=name, query_vectors=[vector],
                                     top_k=distance, filter=body.filter,
                                     radius=body.radius)
            payload = {"chunks": chunks, "total": len(chunks),
                       "query": {"collection": name, "top_k": distance,
                                 "filter": body.filter, "radius": body.radius}}
            return _json(vector_contracts.SearchResult.model_validate(payload))

        async def list_chunks(request, c, caller) -> Response:
            name = validation.collection_name(request.path_params["collection"])
            doc = validation.document_id(request.path_params["document_id"])
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=20)
            chunks = c.vector.document_chunks(client, name, doc)
            return _json(vector_contracts.DocumentChunks.model_validate(
                {"collection": name, "document_id": doc, "count": len(chunks),
                 "chunks": chunks}))

        async def put_chunks(request, c, caller) -> Response:
            name = validation.collection_name(request.path_params["collection"])
            doc = validation.document_id(request.path_params["document_id"])
            body: ChunksWriteRequest = await _body(request, ChunksWriteRequest)
            # The path is authoritative; a mismatch means the caller is about to
            # write somewhere they did not intend, so refuse instead of guessing.
            if body.collection != name:
                raise RestError(422, "invalid_request",
                                f"body collection {body.collection!r} does not match "
                                f"path collection {name!r}")
            if len(body.vectors) != len(body.chunks):
                raise RestError(422, "invalid_request",
                                f"{len(body.chunks)} chunks but {len(body.vectors)} vectors")
            if body.pages is not None and len(body.pages) != len(body.chunks):
                raise RestError(422, "invalid_request",
                                f"{len(body.chunks)} chunks but {len(body.pages)} pages")
            if body.sections is not None and len(body.sections) != len(body.chunks):
                raise RestError(422, "invalid_request",
                                f"{len(body.chunks)} chunks but {len(body.sections)} sections")
            vectors = validation.decode_vectors(body.vectors)
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=30)
            payload = c.vector.upsert_chunks(
                client, collection=name, document_id=doc, chunks=body.chunks,
                vectors=vectors, title=body.title, url=body.url,
                doc_name=body.doc_name, embedding_model=body.embedding_model,
                page=body.page, section=body.section, pages=body.pages,
                sections=body.sections, replace=body.replace)
            return _json(vector_contracts.UpsertResult.model_validate(payload))

        async def delete_chunks(request, c, caller) -> Response:
            name = validation.collection_name(request.path_params["collection"])
            doc = validation.document_id(request.path_params["document_id"])
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=20)
            payload = c.vector.delete_chunks(client, collection=name, document_id=doc)
            return _json(vector_contracts.DeleteResult.model_validate(payload))

        async def backfill(request, c, caller) -> Response:
            name = validation.collection_name(
                request.path_params["collection"])
            body: BackfillRequest = await _body(request, BackfillRequest)
            doc = validation.document_id(body.document_id)
            for item in body.items:
                if not isinstance(item, dict) or not item.get("chunk_id"):
                    raise RestError(422, "invalid_request", "each item needs a chunk_id")
            client = c.vector.client(database=_requested_name(request, RESOURCE_MILVUS_DB, c.settings), timeout=30)
            payload = c.vector.backfill_metadata(
                client, collection=name, document_id=doc, items=body.items)
            return _json(vector_contracts.BackfillResult.model_validate(payload))

        return [
            _route("/vector/collections", ["GET"], SCOPE_READ, SERVER_VECTOR,
                   "collections_list", collections, resource=RESOURCE_MILVUS_DB),
            _route("/vector/collections/{collection}/chunks/backfill", ["POST"],
                   SCOPE_WRITE, SERVER_VECTOR, "chunks_backfill_meta", backfill, resource=RESOURCE_MILVUS_DB),
            _route("/vector/collections", ["POST"], SCOPE_WRITE, SERVER_VECTOR,
                   "collection_ensure", create_collection, resource=RESOURCE_MILVUS_DB),
            _route("/vector/collections/{collection}", ["GET"], SCOPE_READ, SERVER_VECTOR,
                   "collection_describe", describe, resource=RESOURCE_MILVUS_DB),
            # Declared before `{collection}/documents/...`: a drop and a chunk
            # delete have different path shapes, but keeping the collection-level
            # routes together makes the danger obvious in one place.
            _route("/vector/collections/{collection}", ["DELETE"], SCOPE_WRITE,
                   SERVER_VECTOR, "collection_drop", drop_collection, resource=RESOURCE_MILVUS_DB),
            _route("/vector/chunks/search", ["POST"], SCOPE_READ, SERVER_VECTOR,
                   "chunks_search", search, resource=RESOURCE_MILVUS_DB),
            _route("/vector/collections/{collection}/documents/{document_id}/chunks",
                   ["GET"], SCOPE_READ, SERVER_VECTOR, "chunks_list", list_chunks, resource=RESOURCE_MILVUS_DB),
            _route("/vector/collections/{collection}/documents/{document_id}/chunks",
                   ["PUT"], SCOPE_WRITE, SERVER_VECTOR, "chunks_upsert", put_chunks, resource=RESOURCE_MILVUS_DB),
            _route("/vector/collections/{collection}/documents/{document_id}",
                   ["DELETE"], SCOPE_WRITE, SERVER_VECTOR, "chunks_delete", delete_chunks, resource=RESOURCE_MILVUS_DB),
        ]

    def object_routes() -> list[Route]:
        async def list_objects(request, c, caller) -> Response:
            prefix = request.query_params.get("prefix", "")
            bucket = request.query_params.get("bucket") or None
            # Same ceiling the MCP tool applies. The REST route accepted any
            # integer, so `limit=1001` answered past the documented cap and a
            # negative limit silently returned an empty truncated page.
            limit = validation.bounded_limit(
                int(request.query_params.get("limit", 1000)), maximum=1000)
            payload = c.objects.list_objects(prefix=prefix, bucket=bucket, limit=limit)
            return _json(object_contracts.ObjectList.model_validate(payload))

        async def put_object(request, c, caller) -> Response:
            key = validation.object_key(request.path_params["key"])
            _reject_bucket_shaped_key(key, request.method)
            body: ObjectPutRequest = await _body(request, ObjectPutRequest)
            import base64
            import binascii

            try:
                data = base64.b64decode(body.data, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise RestError(422, "invalid_request", "data is not valid base64") from exc
            payload = c.objects.put_object(data, key, body.content_type,
                                           bucket=request.query_params.get("bucket") or None)
            return _json(object_contracts.ObjectWritten.model_validate(payload))

        async def get_object(request, c, caller) -> Response:
            key = validation.object_key(request.path_params["key"])
            _reject_bucket_shaped_key(key, request.method)
            bucket = request.query_params.get("bucket") or None
            payload = c.objects.get_object(key, bucket=bucket,
                                           max_bytes=c.settings.max_inline_object_bytes)
            return _json(object_contracts.ObjectPayload.model_validate(payload))

        async def stat_object(request, c, caller) -> Response:
            """`HEAD`: the object's metadata as real HTTP headers, empty body.

            The metadata has to come from `stat`, not from a GET's payload: a
            GET answers `413` above the inline ceiling, which is what made the
            largest objects the ones with no readable size. Nothing here
            constructs an `ObjectPayload`, so no size limit applies.

            `Content-Length` is the object's, not the response envelope's: an
            HTTP HEAD must describe the representation a GET would return, and
            a client reading it as "size of this object" is reading the only
            thing the header can mean.
            """
            key = validation.object_key(request.path_params["key"])
            _reject_bucket_shaped_key(key, request.method)
            bucket = request.query_params.get("bucket") or None
            stat = object_contracts.ObjectStat.model_validate(
                c.objects.stat_object(key, bucket=bucket))
            headers = {
                "content-length": str(stat.size),
                "content-type": stat.content_type or "application/octet-stream",
                "x-object-bucket": stat.bucket,
                "x-object-key": stat.key,
            }
            if stat.etag:
                headers["etag"] = f'"{stat.etag.strip(chr(34))}"'
            if stat.last_modified:
                headers["last-modified"] = _http_date(stat.last_modified)
            return Response(status_code=200, headers=headers)

        async def delete_object(request, c, caller) -> Response:
            key = validation.object_key(request.path_params["key"])
            _reject_bucket_shaped_key(key, request.method)
            bucket = request.query_params.get("bucket") or None
            payload = c.objects.remove_object(key, bucket=bucket)
            return _json(object_contracts.RemoveResult.model_validate(payload))

        async def presign(request, c, caller) -> Response:
            key = validation.object_key(request.path_params["key"])
            _reject_bucket_shaped_key(key, request.method)
            body = PresignRequest() if not await _has_body(request) else \
                await _body(request, PresignRequest)
            ttl = None
            if body.expires_in is not None:
                ttl = validation.bounded_ttl(body.expires_in)
            payload = c.objects.presign(key, body.method,
                                        request.query_params.get("bucket") or None, ttl)
            return _json(object_contracts.PresignResult.model_validate(payload))

        async def ensure_bucket(request, c, caller) -> Response:
            body = BucketCreate() if not await _has_body(request) else \
                await _body(request, BucketCreate)
            # The query parameter used to be ignored in silence, so
            # `POST /v1/objects/buckets?bucket=foo` answered for the *default*
            # bucket and the caller believed it had created `foo`. Every other
            # object route reads `bucket` from the query string, so accepting it
            # here is the consistent fix — but a query/body disagreement is a
            # caller bug worth naming rather than resolving arbitrarily.
            query_bucket = request.query_params.get("bucket") or None
            if query_bucket and body.bucket and query_bucket != body.bucket:
                raise RestError(
                    422, "invalid_request",
                    f"bucket mismatch: query says {query_bucket!r}, "
                    f"body says {body.bucket!r}",
                    detail={"query": query_bucket, "body": body.bucket})
            name = body.bucket or query_bucket
            _store, created = c.objects.ensure_bucket(bucket=name)
            return _json(object_contracts.BucketResult.model_validate(
                {"bucket": name or c.settings.minio_bucket, "created": created}))

        async def remove_prefix(request, c, caller) -> Response:
            prefix = validation.object_prefix(request.query_params.get("prefix", ""))
            bucket = request.query_params.get("bucket") or None
            limit = validation.bounded_limit(
                int(request.query_params.get("limit", 1000)), maximum=5000)
            payload = c.objects.remove_prefix(prefix, bucket, limit)
            return _json(object_contracts.RemoveResult.model_validate(payload))

        return [
            _route("/objects", ["GET"], SCOPE_READ, SERVER_OBJECT,
                   "object_list", list_objects, resource=RESOURCE_BUCKET),
            # Declared before the catch-all `{key:path}` routes: a prefix delete
            # and a key delete share a path shape, and Starlette matches in
            # declaration order.
            _route("/objects", ["DELETE"], SCOPE_WRITE, SERVER_OBJECT,
                   "object_remove_prefix", remove_prefix, resource=RESOURCE_BUCKET),
            _route("/objects/buckets", ["POST"], SCOPE_WRITE, SERVER_OBJECT,
                   "bucket_ensure", ensure_bucket, resource=RESOURCE_BUCKET),
            _route("/objects/{key:path}/presign", ["POST"], SCOPE_WRITE,
                   SERVER_OBJECT, "object_presign", presign, resource=RESOURCE_BUCKET),
            _route("/objects/{key:path}", ["PUT"], SCOPE_WRITE, SERVER_OBJECT,
                   "object_put", put_object, resource=RESOURCE_BUCKET),
            # HEAD is declared before GET on purpose. Starlette adds HEAD to a
            # GET route automatically, so a HEAD declared after it is never
            # reached: every HEAD was answered by `get_object`, which built the
            # full inline payload (413 above the ceiling) and whose envelope
            # length was mistaken for the object's size.
            _route("/objects/{key:path}", ["HEAD"], SCOPE_READ, SERVER_OBJECT,
                   "object_stat", stat_object, resource=RESOURCE_BUCKET),
            _route("/objects/{key:path}", ["GET"], SCOPE_READ, SERVER_OBJECT,
                   "object_get", get_object, resource=RESOURCE_BUCKET),
            _route("/objects/{key:path}", ["DELETE"], SCOPE_WRITE, SERVER_OBJECT,
                   "object_remove", delete_object, resource=RESOURCE_BUCKET),
        ]

    def graph_routes() -> list[Route]:
        # Parameter lists, one per route shape. They serve two purposes: the
        # handler reads exactly these, and `_reject_unknown_query_params`
        # refuses anything else, so a typo (`order=degree` before it existed)
        # cannot look like it worked.
        COMMON = {"database", "workspace"}
        # The path spellings take the id from the path and nothing else; the
        # query spellings take it from `?entity_id=`. Accepting both on one
        # route would leave "which one wins" undefined.
        ENTITY_PATH = {"database", "workspace"}
        ENTITY_QUERY = {"entity_id", "database", "workspace"}

        async def health_graph(request, c, caller) -> Response:
            _reject_unknown_query_params(request, COMMON, "GET /v1/graph/health")
            return _json(graph_contracts.GraphHealth.model_validate(
                c.graph.health(
                    database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                    workspace=_requested_workspace(request))))

        def _entity_request(request, route: str,
                            extra: set[str] | None = None) -> str:
            """The entity id and the query-parameter whitelist for one request.

            The path spelling and the query spelling accept different query
            parameters (`?entity_id=` is only legal on the query spelling), so
            the whitelist is chosen here, where the form is known, rather than
            at the route table where it is not. `extra` are the route's own
            parameters beyond the id and the resource selectors (`depth`,
            `limit`).
            """
            extra = extra or set()
            if "entity_id" in request.path_params:
                _reject_unknown_query_params(request, ENTITY_PATH | extra, route)
                return _entity_id_from_path(request)
            _reject_unknown_query_params(request, ENTITY_QUERY | extra, route)
            return _entity_id_from_query(request)

        def _entity_id_from_path(request) -> str:
            return validation.entity_id(request.path_params.get("entity_id", ""))

        def _entity_id_from_query(request) -> str:
            """The id as a query parameter.

            Two spellings exist because an entity id may contain `/` (LightRAG
            derives ids from document names): `/v1/graph/nodes/Docs/Features.Md`
            reads as a longer route, and a percent-encoded slash is decoded
            before routing, so the path form cannot carry those ids. The query
            form can, and the path form stays for ids without a slash.
            """
            raw = request.query_params.get("entity_id", "")
            if not raw:
                raise RestError(400, "invalid_request",
                                "entity_id is required as a query parameter")
            return validation.entity_id(raw)

        async def node_get(request, c, caller) -> Response:
            entity_id = _entity_request(request, "GET /v1/graph/node")
            node = c.graph.get_node(
                entity_id, database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=_requested_workspace(request))
            if node is None:
                raise RestError(404, "not_found",
                                f"no node with entity_id {entity_id!r}")
            return _json(graph_contracts.GraphNode.model_validate(node))

        async def nodes_list(request, c, caller) -> Response:
            _reject_unknown_query_params(
                request, {"entity_type", "limit", "cursor", "order",
                          "database", "workspace"},
                "GET /v1/graph/nodes")
            order = request.query_params.get("order", "entity_id")
            if order not in {"entity_id", "degree"}:
                raise RestError(422, "invalid_request",
                                f"order must be 'entity_id' or 'degree', not {order!r}")
            payload = c.graph.list_nodes(
                entity_type=request.query_params.get("entity_type", ""),
                limit=validation.bounded_limit(
                    int(request.query_params.get("limit", 100))),
                cursor=request.query_params.get("cursor", ""),
                database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=_requested_workspace(request),
                order=order)
            return _json(graph_contracts.GraphNodeList.model_validate(payload))

        async def edges_list(request, c, caller) -> Response:
            _reject_unknown_query_params(
                request, {"limit", "cursor", "database", "workspace"},
                "GET /v1/graph/edges")
            payload = c.graph.list_edges(
                limit=validation.bounded_limit(
                    int(request.query_params.get("limit", 100))),
                cursor=request.query_params.get("cursor", ""),
                database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=_requested_workspace(request))
            return _json(graph_contracts.GraphEdgeList.model_validate(payload))

        async def neighbors(request, c, caller) -> Response:
            entity_id = _entity_request(request, "GET /v1/graph/node/neighbors",
                                        {"limit"})
            payload = c.graph.neighbors(
                entity_id, limit=validation.bounded_limit(
                    int(request.query_params.get("limit", 100))),
                database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=_requested_workspace(request))
            return _json(graph_contracts.NeighborList.model_validate(payload))

        async def subgraph(request, c, caller) -> Response:
            entity_id = _entity_request(request, "GET /v1/graph/node/subgraph",
                                        {"depth", "limit"})
            depth = validation.bounded_depth(int(request.query_params.get("depth", 1)))
            limit = validation.bounded_limit(
                int(request.query_params.get("limit", 200)), maximum=1000)
            payload = c.graph.subgraph(entity_id, depth=depth, limit=limit,
                                        database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                                        workspace=_requested_workspace(request))
            return _json(graph_contracts.GraphSubgraph.model_validate(payload))

        async def search(request, c, caller) -> Response:
            _reject_unknown_query_params(
                request, {"q", "limit", "database", "workspace"},
                "GET /v1/graph/search")
            query = validation.non_empty_text(
                request.query_params.get("q", ""), "q", 512)
            limit = validation.bounded_limit(
                int(request.query_params.get("limit", 20)), maximum=100)
            payload = c.graph.search(
                query, limit=limit,
                database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=_requested_workspace(request))
            return _json(graph_contracts.GraphSearchResult.model_validate(payload))

        async def nodes_upsert(request, c, caller) -> Response:
            _reject_unknown_query_params(request, COMMON, "POST /v1/graph/nodes")
            body: GraphNodesWrite = await _body(request, GraphNodesWrite)
            parsed = [graph_contracts.NodeUpsert.model_validate(n).model_dump()
                      for n in body.nodes]
            workspace = _requested_workspace(request)
            written = c.graph.upsert_nodes(
                parsed, database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=workspace)
            return _json(graph_contracts.GraphWriteResult(
                workspace=c.graph.label_for(workspace), nodes_written=written))

        async def edges_upsert(request, c, caller) -> Response:
            _reject_unknown_query_params(request, COMMON, "POST /v1/graph/edges")
            body: GraphEdgesWrite = await _body(request, GraphEdgesWrite)
            parsed = [graph_contracts.EdgeUpsert.model_validate(e).model_dump()
                      for e in body.edges]
            workspace = _requested_workspace(request)
            written = c.graph.upsert_edges(
                parsed, database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=workspace)
            return _json(graph_contracts.GraphWriteResult(
                workspace=c.graph.label_for(workspace), edges_written=written))

        async def edge_delete(request, c, caller) -> Response:
            # Undirected now, so the pair names one relationship from either
            # end. Query parameters rather than a path: an entity_id may contain
            # '/', which a path segment cannot carry unambiguously.
            _reject_unknown_query_params(
                request, {"source", "target", "database", "workspace"},
                "DELETE /v1/graph/edges")
            source = validation.entity_id(request.query_params.get("source", ""))
            target = validation.entity_id(request.query_params.get("target", ""))
            workspace = _requested_workspace(request)
            removed = c.graph.delete_edge(
                source, target,
                database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=workspace)
            return _json(graph_contracts.GraphDeleteResult(
                workspace=c.graph.label_for(workspace), removed=removed))

        async def node_delete(request, c, caller) -> Response:
            entity_id = _entity_request(request, "DELETE /v1/graph/node")
            workspace = _requested_workspace(request)
            removed = c.graph.delete_node(
                entity_id,
                database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=workspace)
            return _json(graph_contracts.GraphDeleteResult(
                workspace=c.graph.label_for(workspace), removed=removed))

        async def source_delete(request, c, caller) -> Response:
            """Remove everything one document contributed to the graph.

            The source id comes from the path, where `/` arrives decoded: a
            LightRAG source id is derived from a document name and may contain
            slashes, so `%2F` works in the segment the way it does not for the
            entity routes (those have a query spelling for it; here the path
            segment is the only spelling).
            """
            _reject_unknown_query_params(
                request, {"database", "workspace"},
                "DELETE /v1/graph/source/{source_id}")
            source_id = validation.source_id(
                request.path_params.get("source_id", ""))
            workspace = _requested_workspace(request)
            payload = c.graph.delete_by_source(
                source_id,
                database=_requested_name(request, RESOURCE_NEO4J_DB, c.settings),
                workspace=workspace)
            return _json(graph_contracts.GraphSourceDeleteResult.model_validate(
                payload))

        return [
            _route("/graph/health", ["GET"], SCOPE_READ, SERVER_GRAPH,
                   "health", health_graph),
            # The query-parameter spellings come first. `/graph/node` is a
            # distinct literal path, so order does not matter for routing, but
            # keeping the pair together makes the reason obvious: an entity id
            # containing `/` cannot be a path segment.
            _route("/graph/node", ["GET"], SCOPE_READ, SERVER_GRAPH,
                   "graph_node_get", node_get, resource=RESOURCE_NEO4J_DB),
            _route("/graph/node", ["DELETE"], SCOPE_WRITE, SERVER_GRAPH,
                   "graph_node_delete", node_delete, resource=RESOURCE_NEO4J_DB),
            _route("/graph/node/neighbors", ["GET"], SCOPE_READ,
                   SERVER_GRAPH, "graph_neighbors", neighbors, resource=RESOURCE_NEO4J_DB),
            _route("/graph/node/subgraph", ["GET"], SCOPE_READ,
                   SERVER_GRAPH, "graph_subgraph", subgraph, resource=RESOURCE_NEO4J_DB),
            _route("/graph/nodes", ["GET"], SCOPE_READ, SERVER_GRAPH,
                   "graph_nodes_list", nodes_list, resource=RESOURCE_NEO4J_DB),
            _route("/graph/nodes", ["POST"], SCOPE_WRITE, SERVER_GRAPH,
                   "graph_nodes_upsert", nodes_upsert, resource=RESOURCE_NEO4J_DB),
            _route("/graph/nodes/{entity_id}", ["GET"], SCOPE_READ, SERVER_GRAPH,
                   "graph_node_get_path", node_get, resource=RESOURCE_NEO4J_DB),
            _route("/graph/nodes/{entity_id}", ["DELETE"], SCOPE_WRITE, SERVER_GRAPH,
                   "graph_node_delete_path", node_delete, resource=RESOURCE_NEO4J_DB),
            _route("/graph/nodes/{entity_id}/neighbors", ["GET"], SCOPE_READ,
                   SERVER_GRAPH, "graph_neighbors_path", neighbors, resource=RESOURCE_NEO4J_DB),
            _route("/graph/nodes/{entity_id}/subgraph", ["GET"], SCOPE_READ,
                   SERVER_GRAPH, "graph_subgraph_path", subgraph, resource=RESOURCE_NEO4J_DB),
            _route("/graph/edges", ["GET"], SCOPE_READ, SERVER_GRAPH,
                   "graph_edges_list", edges_list, resource=RESOURCE_NEO4J_DB),
            _route("/graph/edges", ["POST"], SCOPE_WRITE, SERVER_GRAPH,
                   "graph_edges_upsert", edges_upsert, resource=RESOURCE_NEO4J_DB),
            _route("/graph/edges", ["DELETE"], SCOPE_WRITE, SERVER_GRAPH,
                   "graph_edge_delete", edge_delete, resource=RESOURCE_NEO4J_DB),
            # Deleting by source is the ingestion-side counterpart of
            # `graph_nodes_upsert`: one document's entities and their edges go
            # together, in one call. Separate from `graph_node_delete`, which
            # needs the caller to know every entity id already.
            _route("/graph/source/{source_id}", ["DELETE"], SCOPE_WRITE,
                   SERVER_GRAPH, "graph_source_delete", source_delete,
                   resource=RESOURCE_NEO4J_DB),
            _route("/graph/search", ["GET"], SCOPE_READ, SERVER_GRAPH,
                   "graph_search", search, resource=RESOURCE_NEO4J_DB),
        ]

    def audit_routes() -> list[Route]:
        async def audit_list(request, c, caller) -> Response:
            entries = c.audit.query(
                limit=validation.bounded_limit(
                    int(request.query_params.get("limit", 100)), maximum=1000),
                status=request.query_params.get("status", ""),
                tool=request.query_params.get("tool", ""),
                server=request.query_params.get("server", ""),
                since=request.query_params.get("since", ""))
            return _json(AuditPage.model_validate(
                {"count": len(entries), "entries": entries}))

        async def me(request, c, caller) -> Response:
            role = _role_of(c, caller)
            user = (c.access.get_user(caller.subject)
                    if c.access is not None and caller.subject else None)
            # Plain dicts, not `GrantOut` instances: `CallerIdentity` validates
            # its list items, and a model instance passed where the field is
            # declared as a model is re-validated from its `dict` form, which a
            # nested model does not satisfy. Every member with a grant got a 422
            # here; an admin has no grants, which is why it looked fine.
            grants = ([{"resource": g.resource, "name": g.name, "write": g.write}
                       for g in c.access.grants(caller.subject)]
                      if c.access is not None and caller.subject else [])
            return _json(CallerIdentity(
                subject=caller.subject, client_id=caller.client_id,
                scopes=sorted(caller.scopes), role=role,
                # A deleted account has no row (`user is None`) and every other
                # route already refuses it; reporting `enabled: true` here would
                # have told the client the opposite of what is happening. The
                # deployment owner (the dev token, with no `users` row) stays
                # enabled, which `_is_admin` decides.
                enabled=_is_admin(c, caller) or (user is not None and user.enabled),
                grants=grants))

        return [
            # `allow_disabled`: this is the route a client uses to find out its
            # account was disabled, so it must answer for one. Every other
            # route refuses a disabled subject.
            _route("/me", ["GET"], SCOPE_READ, "gateway", "identity_get", me,
                   allow_disabled=True),
            # `rag:admin`, not `rag:read`: the trail carries every caller's
            # identity, which is more than a reader has any business seeing.
            _route("/audit", ["GET"], SCOPE_ADMIN, "gateway", "audit_list",
                   audit_list),
        ]


    def admin_routes() -> list[Route]:
        """User, grant and quota management. Every route needs `rag:admin`."""

        async def list_users(request, c, caller) -> Response:
            users = c.access.list_users() if c.access else []
            return _json(UserPage.model_validate({
                "count": len(users),
                "users": [UserOut(subject=u.subject, display_name=u.display_name,
                                  role=u.role, enabled=u.enabled).model_dump()
                          for u in users]}))

        async def put_user(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            body: UserCreate = await _body(request, UserCreate)
            user = c.access.put_user(body.subject, role=body.role,
                                     display_name=body.display_name,
                                     password=body.password, enabled=body.enabled)
            return _json(UserOut(subject=user.subject, display_name=user.display_name,
                                 role=user.role, enabled=user.enabled), status=201)

        async def delete_user(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            subject = request.path_params["subject"]
            # Deleting yourself would lock the operator out of the only surface
            # that can recreate an admin.
            if subject == caller.subject:
                raise RestError(422, "invalid_request",
                                "refusing to delete the calling user; ask another "
                                "admin to remove this account")
            if not c.access.delete_user(subject):
                raise RestError(404, "not_found", f"no such user: {subject}")
            return _json(DeletedOut(subject=subject))

        async def list_grants(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            subject = request.path_params["subject"]
            grants = c.access.grants(subject)
            return _json(GrantPage.model_validate({
                "subject": subject, "count": len(grants),
                "grants": [GrantOut(resource=g.resource, name=g.name,
                                    write=g.write).model_dump() for g in grants]}))

        async def put_grant(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            subject = request.path_params["subject"]
            if c.access.get_user(subject) is None:
                raise RestError(404, "not_found", f"no such user: {subject}")
            body: GrantPut = await _body(request, GrantPut)
            c.access.set_grant(subject, body.resource, body.name, write=body.write)
            metrics.AUTH_FAILURES.labels(reason="grant_changed").inc()
            return _json(GrantOut(resource=body.resource, name=body.name,
                                  write=body.write), status=201)

        async def delete_grant(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            subject = request.path_params["subject"]
            resource = request.path_params["resource"]
            name = request.query_params.get("name", "")
            if not name:
                raise RestError(422, "invalid_request",
                                "`name` is required to remove a grant")
            if not c.access.remove_grant(subject, resource, name):
                raise RestError(404, "not_found",
                                f"no grant of {resource} {name!r} for {subject}")
            return _json(GrantRemoved(subject=subject, resource=resource,
                                      name=name))

        async def get_quota(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            subject = request.path_params["subject"]
            window, limit = c.access.quota(subject)
            return _json(QuotaOut(subject=subject, window_secs=window,
                                  max_calls=limit,
                                  explicit=c.access.has_quota_row(subject)))

        async def put_quota(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            subject = request.path_params["subject"]
            if c.access.get_user(subject) is None:
                raise RestError(404, "not_found", f"no such user: {subject}")
            body: QuotaPut = await _body(request, QuotaPut)
            c.access.set_quota(subject, window_secs=body.window_secs,
                               max_calls=body.max_calls)
            return _json(QuotaOut(subject=subject, window_secs=body.window_secs,
                                  max_calls=body.max_calls, explicit=True))

        async def delete_quota(request, c, caller) -> Response:
            if c.access is None:
                raise RestError(503, "unavailable",
                                "access control is not configured on this gateway")
            subject = request.path_params["subject"]
            c.access.delete_quota(subject)
            return _json(QuotaRemoved(subject=subject))

        def _oauth_store(c):
            if c.settings.auth_mode.lower() != "oauth":
                raise RestError(409, "not_oauth",
                                "clients exist only in auth_mode=oauth")
            from rag_store.gateway.store import OAuthStore

            from rag_store.gateway.main import oauth_database
            # Same backend the gateway's OAuth provider uses; the raw path is
            # SQLite only, so a PostgreSQL deployment listed nothing here.
            return OAuthStore(c.settings.database(oauth_database(c.settings)))

        def _client_out(client) -> ClientOut:
            return ClientOut(client_id=client.client_id,
                             client_name=client.client_name or "",
                             redirect_uris=[str(u) for u in client.redirect_uris],
                             scopes=list(client.scope.split()) if client.scope else [])

        async def list_clients(request, c, caller) -> Response:
            clients = _oauth_store(c).list_clients()
            return _json(ClientPage(count=len(clients),
                                    clients=[_client_out(x) for x in clients]))

        async def put_client(request, c, caller) -> Response:
            from mcp.shared.auth import OAuthClientInformationFull
            from pydantic import AnyUrl

            body: ClientCreate = await _body(request, ClientCreate)
            unknown = [x for x in body.scopes if x not in ALL_SCOPES]
            if unknown:
                raise RestError(422, "invalid_scope",
                                f"unknown scopes: {', '.join(unknown)}",
                                detail={"allowed": list(ALL_SCOPES)})
            # The empty scope string means "whatever is asked for", which is the
            # opposite of what seeding a client is for: pin the ceiling here.
            client = OAuthClientInformationFull(
                client_id=body.client_id, client_name=body.client_name or None,
                redirect_uris=[AnyUrl(u) for u in body.redirect_uris],
                scope=" ".join(body.scopes),
                # A public client: no secret, PKCE binds the code to the caller.
                # Unset here, the token endpoint answers "Unsupported auth
                # method: None" — which reads as an auth failure, not a
                # misconfigured registration.
                token_endpoint_auth_method="none")
            _oauth_store(c).put_client(client)
            return _json(_client_out(client), status=201)

        async def delete_client(request, c, caller) -> Response:
            client_id = request.path_params["client_id"]
            if not _oauth_store(c).delete_client(client_id):
                raise RestError(404, "not_found", f"no such client: {client_id}")
            return _json(ClientDeleted(client_id=client_id))

        admin = SCOPE_ADMIN
        return [
            _route("/oauth/clients", ["GET"], admin, "gateway",
                   "oauth_clients_list", list_clients),
            _route("/oauth/clients", ["PUT"], admin, "gateway",
                   "oauth_clients_put", put_client),
            _route("/oauth/clients/{client_id}", ["DELETE"], admin, "gateway",
                   "oauth_clients_delete", delete_client),
            _route("/users", ["GET"], admin, "gateway", "users_list", list_users),
            _route("/users", ["POST"], admin, "gateway", "users_put", put_user),
            _route("/users/{subject}", ["DELETE"], admin, "gateway",
                   "users_delete", delete_user),
            _route("/users/{subject}/grants", ["GET"], admin, "gateway",
                   "grants_list", list_grants),
            _route("/users/{subject}/grants", ["PUT"], admin, "gateway",
                   "grants_put", put_grant),
            _route("/users/{subject}/grants/{resource}", ["DELETE"], admin,
                   "gateway", "grants_delete", delete_grant),
            _route("/users/{subject}/quota", ["GET"], admin, "gateway",
                   "quota_get", get_quota),
            _route("/users/{subject}/quota", ["PUT"], admin, "gateway",
                   "quota_put", put_quota),
            _route("/users/{subject}/quota", ["DELETE"], admin, "gateway",
                   "quota_delete", delete_quota),
        ]

    async def openapi_doc(request: Request, ctx: RestContext, _caller: Caller) -> Response:
        return JSONResponse(openapi(ctx.settings))

    async def not_found(request: Request, ctx: RestContext, _caller: Caller) -> Response:
        raise RestError(404, "not_found",
                        f"no such route: {request.method} {request.url.path}")

    return [
        _route("/openapi.json", ["GET"], SCOPE_READ, "gateway", "rest_openapi",
               openapi_doc),
        _route("/health", ["GET"], SCOPE_READ, "gateway", "rest_health", health),
        *vector_routes(),
        *object_routes(),
        *graph_routes(),
        *audit_routes(),
        *admin_routes(),
        # Last, so every real route above wins. Without it Starlette answers an
        # unknown `/v1/...` with a `text/plain` "Not Found", and a generated
        # client that calls `.json()` raises instead of reporting the error.
        _route("/{path:path}", ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
               SCOPE_READ, "gateway", "rest_not_found", not_found),
    ]


def openapi(settings: Settings | None = None) -> dict:
    """A hand-written OpenAPI 3.1 document for `/v1`.

    Generated rather than hand-maintained: the schemas come from the same
    pydantic models the handlers validate against, so this cannot describe a
    field the API does not accept.
    """
    settings = settings or load_settings()
    from pydantic.json_schema import models_json_schema

    models = [CollectionCreate, ChunksSearchRequest, ChunksWriteRequest,
              ObjectPutRequest, PresignRequest, BucketCreate, BackfillRequest,
              GraphNodesWrite, GraphEdgesWrite, RestHealth, ErrorBody,
              AuditPage, CallerIdentity,
              vector_contracts.CollectionList, vector_contracts.CollectionInfo,
              vector_contracts.EnsureCollectionResult, vector_contracts.SearchResult,
              vector_contracts.DocumentChunks, vector_contracts.UpsertResult,
              vector_contracts.DeleteResult,
              object_contracts.ObjectList, object_contracts.ObjectWritten,
              object_contracts.ObjectPayload, object_contracts.ObjectStat,
              object_contracts.RemoveResult, object_contracts.PresignResult,
              object_contracts.BucketResult,
              vector_contracts.BackfillResult,
              graph_contracts.GraphHealth, graph_contracts.GraphNode,
              graph_contracts.GraphNodeList, graph_contracts.GraphEdge,
              graph_contracts.GraphEdgeList, graph_contracts.NeighborList,
              graph_contracts.GraphSubgraph, graph_contracts.GraphSearchResult,
              graph_contracts.GraphWriteResult, graph_contracts.GraphDeleteResult]
    _, generated = models_json_schema(
        [(model, "validation") for model in models],
        ref_template="#/components/schemas/{model}")
    # pydantic nests the models under `$defs`; OpenAPI wants them directly under
    # components/schemas, which is what the ref_template already points at.
    schemas = generated.get("$defs", generated)

    def ref(model: type[BaseModel]) -> dict:
        return {"$ref": f"#/components/schemas/{model.__name__}"}

    def ok(model: type[BaseModel], *, array: bool = False) -> dict:
        return {"description": "Success", "content": {"application/json": {
            "schema": {"type": "array", "items": ref(model)} if array else ref(model)}}}

    def body(model: type[BaseModel]) -> dict:
        return {"required": True, "content": {"application/json": {"schema": ref(model)}}}

    err = {"description": "Error", "content": {"application/json": {"schema": ref(ErrorBody)}}}
    common_errors = {"401": {"description": "Missing or invalid bearer token",
                             "content": {"application/json": {"schema": ref(ErrorBody)}}},
                     "403": err, "422": err, "502": err}
    errors = {"401": common_errors["401"], "403": err, "422": err, "502": err}

    paths = {
        "/v1/health": {"get": {"operationId": "health", "summary": "Gateway and both storages",
                               "security": [{"bearer": []}],
                               "responses": {"200": ok(RestHealth), **errors}}},
        "/v1/vector/collections": {
            "get": {"operationId": "collections_list", "summary": "List collections",
                    "security": [{"bearer": []}],
                    "responses": {"200": ok(vector_contracts.CollectionList), **errors}},
            "post": {"operationId": "collection_ensure",
                     "summary": "Create a collection and its index (201) or verify it (200)",
                     "security": [{"bearer": []}], "requestBody": body(CollectionCreate),
                     "responses": {"200": ok(vector_contracts.EnsureCollectionResult),
                                   "201": ok(vector_contracts.EnsureCollectionResult),
                                   **errors}}},
        "/v1/vector/collections/{collection}": {
            "get": {"operationId": "collection_describe",
                    "summary": "Dimension, row count and fields of one collection",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("collection")],
                    "responses": {"200": ok(vector_contracts.CollectionInfo), **errors}},
            "delete": {"operationId": "collection_drop",
                       "summary": "Drop a collection and every vector in it (irreversible)",
                       "security": [{"bearer": []}],
                       "parameters": [_path_param("collection")],
                       "responses": {"200": ok(vector_contracts.DropCollectionResult),
                                     "404": err, **errors}}},
        "/v1/vector/chunks/search": {
            "post": {"operationId": "chunks_search",
                     "summary": "Search chunks by embedding",
                     "security": [{"bearer": []}], "requestBody": body(ChunksSearchRequest),
                     "responses": {"200": ok(vector_contracts.SearchResult), **errors}}},
        "/v1/vector/collections/{collection}/documents/{document_id}/chunks": {
            "get": {"operationId": "chunks_list", "summary": "Read a document's chunks",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("collection"), _path_param("document_id")],
                    "responses": {"200": ok(vector_contracts.DocumentChunks), **errors}},
            "put": {"operationId": "chunks_upsert", "summary": "Write a document's chunks",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("collection"), _path_param("document_id")],
                    "requestBody": body(ChunksWriteRequest),
                    "responses": {"200": ok(vector_contracts.UpsertResult), **errors}}},
        "/v1/vector/collections/{collection}/documents/{document_id}": {
            "delete": {"operationId": "chunks_delete", "summary": "Delete a document's chunks",
                       "security": [{"bearer": []}],
                       "parameters": [_path_param("collection"), _path_param("document_id")],
                       "responses": {"200": ok(vector_contracts.DeleteResult), **errors}}},
        "/v1/objects": {
            "get": {"operationId": "object_list", "summary": "List objects under a prefix",
                    "security": [{"bearer": []}],
                    "parameters": [
                        {"name": "prefix", "in": "query", "schema": {"type": "string"}},
                        {"name": "bucket", "in": "query", "schema": {"type": "string"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer",
                                                                    "default": 1000}}],
                    "responses": {"200": ok(object_contracts.ObjectList), **errors}}},
        "/v1/vector/collections/{collection}/chunks/backfill": {
            "post": {"operationId": "chunks_backfill_meta",
                     "summary": "Fill title/url/page on stored chunks without re-embedding",
                     "security": [{"bearer": []}],
                     "parameters": [_path_param("collection")],
                     "requestBody": body(BackfillRequest),
                     "responses": {"200": ok(vector_contracts.BackfillResult), **errors}}},
        "/v1/objects/buckets": {
            "post": {"operationId": "bucket_ensure",
                     "summary": "Create the bucket if it does not exist (idempotent)",
                     "security": [{"bearer": []}], "requestBody": body(BucketCreate),
                     "responses": {"200": ok(object_contracts.BucketResult), **errors}}},
        "/v1/objects/{key}/presign": {
            "post": {"operationId": "object_presign",
                     "summary": "Time-limited URL to read or write the object directly",
                     "security": [{"bearer": []}],
                     "parameters": [_path_param("key"), _bucket_param()],
                     "requestBody": body(PresignRequest),
                     "responses": {"200": ok(object_contracts.PresignResult), **errors}}},
        "/v1/graph/health": {
            "get": {"operationId": "graph_health",
                    "summary": "Neo4j connectivity and workspace counts",
                    "security": [{"bearer": []}],
                    "responses": {"200": ok(graph_contracts.GraphHealth), **errors}}},
        "/v1/graph/nodes": {
            "get": {"operationId": "graph_nodes_list", "summary": "Page of entities",
                    "security": [{"bearer": []}],
                    "parameters": [
                        {"name": "entity_type", "in": "query",
                         "schema": {"type": "string"}},
                        {"name": "cursor", "in": "query", "schema": {"type": "string"}},
                        {"name": "limit", "in": "query",
                         "schema": {"type": "integer", "default": 100}}],
                    "responses": {"200": ok(graph_contracts.GraphNodeList), **errors}},
            "post": {"operationId": "graph_nodes_upsert", "summary": "Merge entities",
                     "security": [{"bearer": []}], "requestBody": body(GraphNodesWrite),
                     "responses": {"200": ok(graph_contracts.GraphWriteResult),
                                   **errors}}},
        # The query-parameter spelling is the one an entity id containing `/`
        # needs; the path spelling is kept for ids without one. Both are
        # documented because a generated client should see both.
        "/v1/graph/node": {
            "get": {"operationId": "graph_node_get", "summary": "One entity",
                    "security": [{"bearer": []}],
                    "parameters": [_query_param("entity_id", required=True)],
                    "responses": {"200": ok(graph_contracts.GraphNode),
                                  "404": err, **errors}},
            "delete": {"operationId": "graph_node_delete",
                       "summary": "Delete an entity and its edges",
                       "security": [{"bearer": []}],
                       "parameters": [_query_param("entity_id", required=True)],
                       "responses": {"200": ok(graph_contracts.GraphDeleteResult),
                                     **errors}}},
        "/v1/graph/node/neighbors": {
            "get": {"operationId": "graph_neighbors",
                    "summary": "Relationships touching an entity, with direction",
                    "security": [{"bearer": []}],
                    "parameters": [_query_param("entity_id", required=True),
                                   {"name": "limit", "in": "query",
                                    "schema": {"type": "integer", "default": 100}}],
                    "responses": {"200": ok(graph_contracts.NeighborList), **errors}}},
        "/v1/graph/node/subgraph": {
            "get": {"operationId": "graph_subgraph",
                    "summary": "An entity and everything within N hops",
                    "security": [{"bearer": []}],
                    "parameters": [_query_param("entity_id", required=True),
                                   _query_param("depth", schema={"type": "integer",
                                                                 "default": 1,
                                                                 "maximum": 3}),
                                   {"name": "limit", "in": "query",
                                    "schema": {"type": "integer", "default": 200,
                                               "maximum": 1000}}],
                    "responses": {"200": ok(graph_contracts.GraphSubgraph), **errors}}},
        "/v1/graph/nodes/{entity_id}": {
            "get": {"operationId": "graph_node_get_path", "summary": "One entity",
                    "description": "Path spelling; use /v1/graph/node for an id "
                                   "containing '/'.",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("entity_id")],
                    "responses": {"200": ok(graph_contracts.GraphNode),
                                  "404": err, **errors}},
            "delete": {"operationId": "graph_node_delete_path",
                       "summary": "Delete an entity and its edges",
                       "security": [{"bearer": []}],
                       "parameters": [_path_param("entity_id")],
                       "responses": {"200": ok(graph_contracts.GraphDeleteResult),
                                     **errors}}},
        "/v1/graph/nodes/{entity_id}/neighbors": {
            "get": {"operationId": "graph_neighbors_path",
                    "summary": "Relationships touching an entity, with direction",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("entity_id")],
                    "responses": {"200": ok(graph_contracts.NeighborList), **errors}}},
        "/v1/graph/nodes/{entity_id}/subgraph": {
            "get": {"operationId": "graph_subgraph_path",
                    "summary": "An entity and everything within N hops",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("entity_id")],
                    "responses": {"200": ok(graph_contracts.GraphSubgraph), **errors}}},
        "/v1/graph/edges": {
            "get": {"operationId": "graph_edges_list", "summary": "Page of relations",
                    "security": [{"bearer": []}],
                    "parameters": [
                        {"name": "cursor", "in": "query", "schema": {"type": "string"}},
                        {"name": "limit", "in": "query",
                         "schema": {"type": "integer", "default": 100}}],
                    "responses": {"200": ok(graph_contracts.GraphEdgeList), **errors}},
            "post": {"operationId": "graph_edges_upsert",
                     "summary": "Merge relations (undirected)",
                     "security": [{"bearer": []}], "requestBody": body(GraphEdgesWrite),
                     "responses": {"200": ok(graph_contracts.GraphWriteResult),
                                   **errors}},
            "delete": {"operationId": "graph_edge_delete",
                       "summary": "Delete one relation; either end names it",
                       "security": [{"bearer": []}],
                       "parameters": [
                           {"name": "source", "in": "query", "required": True,
                            "schema": {"type": "string"}},
                           {"name": "target", "in": "query", "required": True,
                            "schema": {"type": "string"}}],
                       "responses": {"200": ok(graph_contracts.GraphDeleteResult),
                                     **errors}}},
        "/v1/graph/search": {
            "get": {"operationId": "graph_search",
                    "summary": "Entities whose id or description contains q",
                    "description": ("Substring match, case-insensitive. Hits are "
                                    "returned under `hits`; `total` equals "
                                    "`len(hits)` and `truncated` says whether "
                                    "more nodes matched than `limit`."),
                    "security": [{"bearer": []}],
                    "parameters": [
                        {"name": "q", "in": "query", "required": True,
                         "schema": {"type": "string"}},
                        {"name": "limit", "in": "query",
                         "schema": {"type": "integer", "default": 20,
                                    "maximum": 100}}],
                    "responses": {"200": ok(graph_contracts.GraphSearchResult),
                                  **errors}}},
        "/v1/me": {
            "get": {"operationId": "identity_get",
                    "summary": "The caller's own identity, scopes and grants",
                    "security": [{"bearer": []}],
                    "responses": {"200": ok(CallerIdentity), **errors}}},
        "/v1/audit": {
            "get": {"operationId": "audit_list",
                    "summary": "Audited calls, newest first (requires rag:admin)",
                    "security": [{"bearer": []}],
                    "parameters": [
                        {"name": "limit", "in": "query",
                         "schema": {"type": "integer", "default": 100,
                                    "maximum": 1000}},
                        {"name": "status", "in": "query", "schema": {"type": "string"}},
                        {"name": "tool", "in": "query", "schema": {"type": "string"}},
                        {"name": "server", "in": "query", "schema": {"type": "string"}},
                        {"name": "since", "in": "query",
                         "schema": {"type": "string", "format": "date-time"}}],
                    "responses": {"200": ok(AuditPage), **errors}}},
        "/v1/objects/{key}": {
            "put": {"operationId": "object_put", "summary": "Write an object (base64 body)",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("key"), _bucket_param()],
                    "requestBody": body(ObjectPutRequest),
                    "responses": {"200": ok(object_contracts.ObjectWritten), **errors}},
            "get": {"operationId": "object_get", "summary": "Read an object (base64 body)",
                    "security": [{"bearer": []}],
                    "parameters": [_path_param("key"), _bucket_param()],
                    "responses": {"200": ok(object_contracts.ObjectPayload), **errors}},
            "head": {"operationId": "object_stat",
                     "summary": "Object metadata in HTTP headers, no body",
                     "description": ("Returns `Content-Length` (the object's "
                                     "byte count), `Content-Type`, `ETag` and "
                                     "`Last-Modified`, plus `X-Object-Bucket` "
                                     "and `X-Object-Key`. Not subject to the "
                                     "inline size limit: an object too large "
                                     "for `GET` still answers 200 here."),
                     "security": [{"bearer": []}],
                     "parameters": [_path_param("key"), _bucket_param()],
                     "responses": {
                         "200": {
                             "description": "The object exists; metadata is in the headers",
                             "headers": {
                                 "Content-Length": {"schema": {"type": "integer"},
                                                    "description": "Object size in bytes"},
                                 "Content-Type": {"schema": {"type": "string"}},
                                 "ETag": {"schema": {"type": "string"}},
                                 "Last-Modified": {"schema": {"type": "string"}},
                                 "X-Object-Bucket": {"schema": {"type": "string"}},
                                 "X-Object-Key": {"schema": {"type": "string"}},
                             }},
                         **errors}},
            "delete": {"operationId": "object_remove", "summary": "Remove an object",
                       "security": [{"bearer": []}],
                       "parameters": [_path_param("key"), _bucket_param()],
                       "responses": {"200": ok(object_contracts.RemoveResult), **errors}}},
    }

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "rag-store gateway",
            "version": settings.service_version,
            "description": ("REST/JSON surface over the Milvus vector store, the MinIO "
                            "object store and the Neo4j graph store. The same operations "
                            "are available as MCP tools when RAG_STORE_MCP_ENABLED=true."),
        },
        "servers": [{"url": settings.rest_base_url}],
        "components": {"schemas": schemas, "securitySchemes": {"bearer": {
            "type": "http", "scheme": "bearer",
            "description": "OAuth 2.1 access token (or RAG_STORE_DEV_TOKEN in dev mode)"}}},
        "paths": paths,
    }


def _path_param(name: str) -> dict:
    return {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}


def _query_param(name: str, *, required: bool = False,
                 schema: dict | None = None) -> dict:
    return {"name": name, "in": "query", "required": required,
            "schema": schema or {"type": "string"}}


def _bucket_param() -> dict:
    """`?bucket=` is accepted on every object route, including the writes.

    Listed here rather than inline so a route added later cannot quietly omit
    it — an `?bucket=` a client sends and the server ignores is the worst case:
    the write succeeds into the wrong bucket and the response says otherwise.
    """
    return {"name": "bucket", "in": "query", "schema": {"type": "string"},
            "description": "Target bucket; defaults to MINIO_BUCKET"}


def rest_context(settings: Settings | None = None) -> RestContext:
    """The shared stores, for `app.state.rest` and for tests."""
    settings = settings or load_settings()
    from rag_store.graph.service import GraphStore
    from rag_store.object.service import ObjectStore

    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore
    from rag_store.gateway.ratelimit import build_rate_limiter

    access_database = settings.audit_database.with_name("access.sqlite3")
    access = AccessStore(settings.database(access_database))
    return RestContext(settings=settings,
                       audit=AuditLog(settings.database(settings.audit_database)),
                       vector=VectorStore(settings), objects=ObjectStore(settings),
                       graph=GraphStore(settings), access=access,
                       policies=PolicyStore(access),
                       limiter=build_rate_limiter(settings.database(access_database),
                                                  enabled=settings.rate_limit_enabled))
