"""MCP service: object storage (MinIO).

Small artifacts travel inline as base64; large ones get a presigned URL so the
bytes never enter the JSON-RPC channel.
"""
from __future__ import annotations

import base64
import binascii
import logging

from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from rag_store.object import contracts
from rag_store.object.service import ObjectStore, ObjectStoreError
from rag_store.sdk import validation
from rag_store.sdk.audit import AuditLog
from rag_store.sdk.auth import (SCOPE_READ, SCOPE_WRITE, ScopeGuardMiddleware,
                              StaticTokenVerifier)
from rag_store.sdk.middleware import AuditMiddleware
from rag_store.sdk.settings import Settings, load_settings

logger = logging.getLogger(__name__)

SERVER_NAME = "object"

TOOL_SCOPES = {
    "health": SCOPE_READ,
    "object_stat": SCOPE_READ,
    "object_get": SCOPE_READ,
    "object_list": SCOPE_READ,
    "presign_get": SCOPE_READ,
    "bucket_ensure": SCOPE_WRITE,
    "object_put": SCOPE_WRITE,
    "object_remove": SCOPE_WRITE,
    "object_remove_prefix": SCOPE_WRITE,
    "presign_put": SCOPE_WRITE,
}


def _fail(exc: Exception) -> ToolError:
    if isinstance(exc, (ObjectStoreError, validation.ValidationFailure, ValueError)):
        return ToolError(str(exc))
    return ToolError(f"{type(exc).__name__}: {exc}")


def build_server(settings: Settings | None = None,
                 audit: AuditLog | None = None,
                 token_verifier: TokenVerifier | None = None) -> MCPServer:
    """Construct the object MCP service.

    Auth mirrors `rag_store.vector.server.build_server`: a gateway-supplied
    verifier in `oauth` mode, the shared dev token otherwise.
    """
    settings = settings or load_settings()
    audit = audit or AuditLog(settings.audit_database)
    store = ObjectStore(settings)
    oauth_mode = settings.auth_mode.lower() == "oauth"

    server = MCPServer(
        name="rag-store-object",
        title="rag-store object storage",
        description="MinIO bucket for original documents and conversion artifacts.",
        instructions=(
            "Use object_get for small artifacts (JSON/Markdown) and presign_get for "
            "originals and archives. Keys look like documents/<doc_id>/<name> and "
            "conversions/<conversion_id>/... ."),
        version=settings.service_version,
        # Auth settings are always present, so the SDK installs its bearer
        # middleware and puts the verified caller into the request scope. In
        # oauth mode the gateway supplies a verifier backed by the OAuth store;
        # omitting it here was a hole: the transport accepted any request and
        # every tool call looked anonymous, including ones with a valid token.
        auth=AuthSettings(
            issuer_url=settings.base_url,
            resource_server_url=f"{settings.base_url}/mcp/{SERVER_NAME}",
            validate_token_resource=False),
        token_verifier=(token_verifier if oauth_mode
                        else StaticTokenVerifier(settings.dev_token,
                                                 settings.dev_scope_list)),
        middleware=[
            AuditMiddleware(SERVER_NAME, audit),
            ScopeGuardMiddleware(TOOL_SCOPES, SERVER_NAME, allow_anonymous=not oauth_mode),
        ],
    )

    # ------------------------------------------------------------- read
    @server.tool()
    def health() -> contracts.ObjectHealth:
        """Connectivity check: endpoint, bucket and the visible bucket list."""
        return validation.validate_output(
            contracts.ObjectHealth, store.health(),
            server=SERVER_NAME, tool="health")

    @server.tool()
    def object_stat(key: str, bucket: str | None = None) -> contracts.ObjectStat:
        """Size, ETag and content type of one object."""
        try:
            payload = store.stat_object(validation.object_key(key), bucket)
            return validation.validate_output(
                contracts.ObjectStat, payload,
                server=SERVER_NAME, tool="object_stat")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def object_get(key: str, bucket: str | None = None) -> contracts.ObjectPayload:
        """Read a small object as base64.

        Above `RAG_STORE_MAX_INLINE_KB` the call fails with a hint to use presign_get.
        """
        try:
            payload = store.get_object(validation.object_key(key), bucket,
                                       max_bytes=settings.max_inline_object_bytes)
            return validation.validate_output(
                contracts.ObjectPayload, payload,
                server=SERVER_NAME, tool="object_get")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def object_list(prefix: str = "", bucket: str | None = None,
                    limit: int = 200) -> contracts.ObjectList:
        """List objects under a prefix (recursive), capped at `limit`."""
        try:
            if limit < 1 or limit > 1000:
                raise validation.ValidationFailure("limit must be between 1 and 1000")
            clean = validation.object_prefix(prefix) if prefix else ""
            payload = store.list_objects(clean, bucket, limit=limit)
            return validation.validate_output(
                contracts.ObjectList, payload,
                server=SERVER_NAME, tool="object_list")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def presign_get(key: str, bucket: str | None = None,
                    expires_in: int | None = None) -> contracts.PresignResult:
        """One-time URL to download an object directly from MinIO."""
        try:
            ttl = _ttl(expires_in)
            payload = store.presign(validation.object_key(key), "GET", bucket, ttl)
            return validation.validate_output(
                contracts.PresignResult, payload,
                server=SERVER_NAME, tool="presign_get")
        except Exception as exc:
            raise _fail(exc) from exc

    # ------------------------------------------------------------ write
    @server.tool()
    def bucket_ensure(bucket: str | None = None) -> contracts.BucketResult:
        """Create the bucket if it does not exist yet.

        The only call that creates a bucket. Every write (object_put, presign_put)
        requires the bucket to exist already, so a typo in a bucket name fails
        instead of silently creating a second one.
        """
        try:
            name = bucket or settings.minio_bucket
            _, created = store.ensure_bucket(bucket=name)
            return validation.validate_output(
                contracts.BucketResult, {"bucket": name, "created": created},
                server=SERVER_NAME, tool="bucket_ensure")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def object_put(key: str, data: str, content_type: str = "application/octet-stream",
                   bucket: str | None = None,
                   encoding: str = "base64") -> contracts.ObjectWritten:
        """Write a small object from a base64 body.

        For originals above the inline limit, take presign_put and upload directly.

        The bucket must already exist: a write never creates one, so a mistyped
        `bucket` fails here instead of scattering objects into a new bucket.
        Call `bucket_ensure` first when the bucket is genuinely new.
        """
        try:
            if encoding != "base64":
                raise validation.ValidationFailure("only base64 inline uploads are supported")
            try:
                payload = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise validation.ValidationFailure("data is not valid base64") from exc
            if len(payload) > settings.max_inline_object_bytes:
                raise validation.ValidationFailure(
                    f"object is {len(payload)} bytes, above the "
                    f"{settings.max_inline_object_bytes}-byte inline limit; use presign_put")
            result = store.put_object(payload, validation.object_key(key),
                                      content_type, bucket)
            return validation.validate_output(
                contracts.ObjectWritten, result,
                server=SERVER_NAME, tool="object_put")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def object_remove(key: str, bucket: str | None = None) -> contracts.RemoveResult:
        """Delete one object."""
        try:
            payload = store.remove_object(validation.object_key(key), bucket)
            return validation.validate_output(
                contracts.RemoveResult, payload,
                server=SERVER_NAME, tool="object_remove")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def object_remove_prefix(prefix: str, bucket: str | None = None,
                             limit: int = 1000) -> contracts.RemoveResult:
        """Delete every object under a prefix (conversion artifact cleanup)."""
        try:
            if limit < 1 or limit > 5000:
                raise validation.ValidationFailure("limit must be between 1 and 5000")
            payload = store.remove_prefix(validation.object_prefix(prefix), bucket, limit)
            return validation.validate_output(
                contracts.RemoveResult, payload,
                server=SERVER_NAME, tool="object_remove_prefix")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def presign_put(key: str, bucket: str | None = None,
                    expires_in: int | None = None) -> contracts.PresignResult:
        """One-time URL to upload an object directly to MinIO.

        The bucket must already exist (see `bucket_ensure`); a presigned PUT to
        a missing bucket would otherwise fail at MinIO with an opaque error.
        """
        try:
            ttl = _ttl(expires_in)
            payload = store.presign(validation.object_key(key), "PUT", bucket, ttl)
            return validation.validate_output(
                contracts.PresignResult, payload,
                server=SERVER_NAME, tool="presign_put")
        except Exception as exc:
            raise _fail(exc) from exc

    def _ttl(expires_in: int | None) -> int:
        if expires_in is None:
            return settings.presign_ttl
        if expires_in < 60 or expires_in > 7 * 24 * 3600:
            raise validation.ValidationFailure("expires_in must be between 60 and 604800 seconds")
        return expires_in

    logger.info("object MCP service ready auth_mode=%s endpoint=%s",
                settings.auth_mode, store.endpoints.minio_endpoint())
    return server
