"""MCP service: the vector store (Milvus).

Tool surface is deliberately narrow — nine tools covering the complete lifecycle
of a chunk collection. Every write goes through the same validation and audit
path; every read returns the same `RetrievedChunk` contract.
"""
from __future__ import annotations

import logging

from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from rag_store.sdk import validation
from rag_store.sdk.audit import AuditLog
from rag_store.sdk.auth import (SCOPE_READ, SCOPE_WRITE, ScopeGuardMiddleware,
                              StaticTokenVerifier)
from rag_store.sdk.middleware import AuditMiddleware
from rag_store.sdk.settings import Settings, load_settings
from rag_store.vector import contracts
from rag_store.vector.service import VectorStore, VectorStoreError

logger = logging.getLogger(__name__)

SERVER_NAME = "vector"

TOOL_SCOPES = {
    "health": SCOPE_READ,
    "collections_list": SCOPE_READ,
    "collection_describe": SCOPE_READ,
    "chunks_search": SCOPE_READ,
    "collection_ensure": SCOPE_WRITE,
    "collection_drop": SCOPE_WRITE,
    "chunks_upsert": SCOPE_WRITE,
    "chunks_delete": SCOPE_WRITE,
    "chunks_backfill_meta": SCOPE_WRITE,
    "chunks_list": SCOPE_READ,
}


def _fail(exc: Exception) -> ToolError:
    """Turn a service-level failure into an anticipated, auditable tool error."""
    if isinstance(exc, (VectorStoreError, validation.ValidationFailure, ValueError)):
        return ToolError(str(exc))
    return ToolError(f"{type(exc).__name__}: {exc}")


def build_server(settings: Settings | None = None,
                 audit: AuditLog | None = None,
                 token_verifier: TokenVerifier | None = None) -> MCPServer:
    """Construct the vector MCP service.

    Auth: in `oauth` mode the gateway passes a verifier backed by its OAuth
    store; in `dev` mode the service verifies the shared `RAG_STORE_DEV_TOKEN` itself.
    Either way the bearer token is checked on the way in, so a tool call always
    has a caller whose scopes `ScopeGuardMiddleware` can enforce.
    """
    settings = settings or load_settings()
    audit = audit or AuditLog(settings.audit_database)
    store = VectorStore(settings)
    oauth_mode = settings.auth_mode.lower() == "oauth"

    server = MCPServer(
        name="rag-store-vector",
        title="rag-store vector store",
        description="Milvus collections holding document chunks and their embeddings.",
        instructions=(
            "Search with chunks_search: it returns a list of chunks, each carrying "
            "chunk_id, document_id, text, title, url and page. Indexing is two steps: "
            "collection_ensure, then chunks_upsert with pre-computed vectors."),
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
    def health() -> contracts.VectorHealth:
        """Connectivity and the collection list of the configured Milvus."""
        return validation.validate_output(contracts.VectorHealth, store.health(),
                                          server=SERVER_NAME, tool="health")

    @server.tool()
    def collections_list() -> contracts.CollectionList:
        """List collections in the configured Milvus database."""
        try:
            client = store.client(timeout=10)
            return validation.validate_output(
                contracts.CollectionList, store.list_collections(client),
                server=SERVER_NAME, tool="collections_list")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def collection_describe(collection: str) -> contracts.CollectionInfo:
        """Describe one collection: vector dimension, row count and field names."""
        try:
            name = validation.collection_name(collection)
            client = store.client(timeout=10)
            payload = store.describe(client, name)
            return validation.validate_output(
                contracts.CollectionInfo, payload,
                server=SERVER_NAME, tool="collection_describe")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def chunks_search(collection: str, query_vector: str, top_k: int = 5,
                      encoding: str = "f32_base64",
                      filter: str | None = None) -> contracts.SearchResult:
        """Retrieve the top-k chunks most similar to `query_vector`.

        `query_vector` is a little-endian float32 array, base64 encoded. Returns a
        chunk list with chunk_id, document_id, content, title, url, page, score
        and distance (`1 - score`, so a smaller value is closer).
        """
        try:
            name = validation.collection_name(collection)
            distance = validation.bounded_top_k(top_k, maximum=settings.max_top_k)
            vector = validation.decode_query_vector(query_vector, encoding)
            client = store.client(timeout=15)
            chunks = store.search(client, collection=name, query_vectors=[vector],
                                  top_k=distance, filter=filter)
            payload = {
                "chunks": chunks,
                "total": len(chunks),
                "query": {"collection": name, "top_k": distance, "filter": filter},
            }
            return validation.validate_output(
                contracts.SearchResult, payload,
                server=SERVER_NAME, tool="chunks_search")
        except Exception as exc:
            raise _fail(exc) from exc

    # ------------------------------------------------------------ write
    @server.tool()
    def collection_ensure(collection: str, dimension: int) -> contracts.EnsureCollectionResult:
        """Create the collection, its index and load it if missing; verify the dimension."""
        try:
            name = validation.collection_name(collection)
            if dimension < 1 or dimension > 65536:
                raise validation.ValidationFailure("dimension must be between 1 and 65536")
            client = store.client(timeout=20)
            payload = store.ensure_collection(client, name, dimension)
            return validation.validate_output(
                contracts.EnsureCollectionResult, payload,
                server=SERVER_NAME, tool="collection_ensure")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def collection_drop(collection: str) -> contracts.DropCollectionResult:
        """Delete a collection and every vector in it. Irreversible.

        Separate from `collection_ensure` on purpose: destruction is never a
        flag on a create call, so a mistyped name cannot wipe a collection.
        """
        try:
            name = validation.collection_name(collection)
            client = store.client(timeout=20)
            payload = store.drop_collection(client, name)
            return validation.validate_output(
                contracts.DropCollectionResult, payload,
                server=SERVER_NAME, tool="collection_drop")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def chunks_upsert(collection: str, document_id: str, chunks: list[str],
                      vectors: list[str], title: str = "", url: str = "",
                      page: int | None = None, doc_name: str = "",
                      embedding_model: str = "", section: str | None = None,
                      pages: list[int | None] | None = None,
                      sections: list[str | None] | None = None,
                      encoding: str = "f32_base64",
                      replace: bool = False) -> contracts.UpsertResult:
        """Write chunk text plus pre-computed vectors for one document.

        `vectors` are base64 little-endian float32 blobs, one per chunk. With
        `replace=True` stale trailing chunks of the document are removed.

        `pages` / `sections` give per-chunk provenance (one entry per chunk);
        `page` / `section` are the document-wide fallback used when they are
        omitted. Per-chunk values win, because a chunk from page 12 must not
        inherit the page of the document's first chunk.
        """
        try:
            name = validation.collection_name(collection)
            doc = validation.document_id(document_id)
            if not chunks:
                raise validation.ValidationFailure("chunks must not be empty")
            if encoding != "f32_base64":
                raise validation.ValidationFailure("vectors must be encoded as f32_base64")
            # Validate provenance lengths at the tool boundary, not only in the
            # store: a mismatched list would otherwise silently pair chunk 0
            # with page 1 and leave the last chunk unlabelled.
            if pages is not None and len(pages) != len(chunks):
                raise validation.ValidationFailure(
                    f"{len(chunks)} chunks but {len(pages)} page numbers")
            if sections is not None and len(sections) != len(chunks):
                raise validation.ValidationFailure(
                    f"{len(chunks)} chunks but {len(sections)} sections")
            decoded = validation.decode_vectors(vectors)
            client = store.client(timeout=30)
            payload = store.upsert_chunks(
                client, collection=name, document_id=doc, chunks=chunks,
                vectors=decoded, title=title, url=url, page=page,
                doc_name=doc_name, embedding_model=embedding_model,
                section=section, pages=pages, sections=sections, replace=replace)
            return validation.validate_output(
                contracts.UpsertResult, payload,
                server=SERVER_NAME, tool="chunks_upsert")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def chunks_list(collection: str, document_id: str) -> contracts.DocumentChunks:
        """List every stored chunk of one document, in chunk order.

        Reads back what a previous write recorded (page, section, title, url), so
        a re-index can carry that provenance forward instead of blanking it.
        """
        try:
            name = validation.collection_name(collection)
            doc = validation.document_id(document_id)
            client = store.client(timeout=20)
            chunks = store.document_chunks(client, name, doc)
            payload = {"collection": name, "document_id": doc,
                       "count": len(chunks),
                       "chunks": [validation.validate_output(
                           contracts.RetrievedChunk, chunk,
                           server=SERVER_NAME, tool="chunks_list") for chunk in chunks]}
            return contracts.DocumentChunks.model_validate(payload)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def chunks_delete(collection: str, document_id: str) -> contracts.DeleteResult:
        """Delete every chunk of one document (the document row is untouched)."""
        try:
            name = validation.collection_name(collection)
            doc = validation.document_id(document_id)
            client = store.client(timeout=20)
            payload = store.delete_chunks(client, collection=name, document_id=doc)
            return validation.validate_output(
                contracts.DeleteResult, payload,
                server=SERVER_NAME, tool="chunks_delete")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def chunks_backfill_meta(collection: str, document_id: str,
                             items: list[dict]) -> contracts.BackfillResult:
        """Fill title/url/page on existing chunks without re-embedding.

        `items` is a list of `{chunk_id, title?, url?, page?, section?}`.
        """
        try:
            name = validation.collection_name(collection)
            doc = validation.document_id(document_id)
            if not items:
                raise validation.ValidationFailure("items must not be empty")
            for item in items:
                if not isinstance(item, dict) or not item.get("chunk_id"):
                    raise validation.ValidationFailure("each item needs a chunk_id")
            client = store.client(timeout=30)
            payload = store.backfill_metadata(client, collection=name,
                                              document_id=doc, items=items)
            return validation.validate_output(
                contracts.BackfillResult, payload,
                server=SERVER_NAME, tool="chunks_backfill_meta")
        except Exception as exc:
            raise _fail(exc) from exc

    logger.info("vector MCP service ready auth_mode=%s uri=%s",
                settings.auth_mode, store.endpoints.milvus_uri())
    return server
