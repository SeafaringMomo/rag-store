"""Contract tests for the MCP layer, run in-process against the SDK client.

No Milvus or MinIO server is needed: the service objects are substituted with
fakes, so these tests pin the *contract* (tool names, scopes, response shape,
validation, audit) rather than the storage backends.
"""
from __future__ import annotations

import asyncio
import base64
import sqlite3
from pathlib import Path

import numpy as np
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from rag_store.sdk import validation
from rag_store.sdk.audit import AuditLog
from rag_store.sdk.settings import Settings


def settings_for(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        gateway_host="127.0.0.1", gateway_port=8765, public_url="", auth_mode="dev",
        dev_token="test-token", dev_scopes="rag:read,rag:write,rag:admin",
        admin_password="", access_token_ttl=3600, refresh_token_ttl=3600,
        max_body_bytes=8 * 1024 * 1024, max_inline_object_bytes=1024 * 1024,
        presign_ttl=900, service_version="test",
        audit_database=tmp_path / "audit.sqlite3",
        # Pinned empty: `Settings` reads `.env` at import, so a checkout
        # configured for PostgreSQL would otherwise point the test suite at
        # the deployment's own database.
        database_url="", database_schema="ragstore",
        milvus_uri="http://127.0.0.1:19530", milvus_token="", milvus_database="",
        milvus_collection="tmp_documents", minio_endpoint="127.0.0.1:9000",
        minio_access_key="minioadmin", minio_secret_key="minioadmin",
        minio_bucket="test-documents", minio_secure=False,
    )
    base.update(overrides)
    return Settings(**base)


def run(coro):
    return asyncio.run(coro)


def flattened(error: BaseExceptionGroup) -> list[BaseException]:
    """All leaf exceptions: the SDK's task group nests them one level deep."""
    return [leaf for group in error.exceptions for leaf in
            (flattened(group) if isinstance(group, BaseExceptionGroup) else [group])]


def payload(result) -> dict:
    """Extract the structured payload from a CallToolResult.

    A tool annotated with a pydantic return model publishes an output schema, so
    the SDK also fills `structured_content`; the text block holds the same JSON
    for clients that ignore structured output.
    """
    if result.structured_content is not None:
        return result.structured_content
    import json
    return json.loads(result.content[0].text)


# --------------------------------------------------------------- encoding
def test_vector_roundtrip_is_exact_enough() -> None:
    vector = np.linspace(-1.0, 1.0, 1024, dtype="<f4")
    encoded = validation.encode_vector(vector)
    decoded = validation.decode_query_vector(encoded)
    assert len(decoded) == 1024
    assert np.allclose(decoded, vector, atol=1e-6)


def test_decode_rejects_wrong_dimension_and_bad_base64() -> None:
    good = validation.encode_vector([1.0, 2.0, 3.0])
    with pytest.raises(validation.ValidationFailure, match="dimension"):
        validation.decode_vectors([good, validation.encode_vector([1.0, 2.0])])
    with pytest.raises(validation.ValidationFailure, match="base64"):
        validation.decode_vectors(["not-base64!!"])


def test_semantic_validators() -> None:
    assert validation.collection_name(" tmp_documents ") == "tmp_documents"
    with pytest.raises(validation.ValidationFailure):
        validation.collection_name("bad-name")
    with pytest.raises(validation.ValidationFailure):
        validation.object_key("documents/../secret")
    with pytest.raises(validation.ValidationFailure):
        validation.bounded_top_k(0)


# --------------------------------------------------------------- vector MCP
class FakeVectorStore:
    endpoints = type("E", (), {"milvus_uri": staticmethod(lambda: "http://fake:19530"),
                               "minio_endpoint": staticmethod(lambda: "fake:9000"),
                               "milvus_database": staticmethod(lambda: "")})()

    def __init__(self) -> None:
        self.written: dict = {}

    def health(self) -> dict:
        return {"status": "connected", "uri": "http://fake:19530", "database": "default",
                "collections": ["tmp_documents"]}

    def client(self, **_: object):
        return object()

    def list_collections(self, client, database=None) -> dict:
        return {"names": ["tmp_documents"], "database": database or "default"}

    def describe(self, client, name) -> dict:
        return {"name": name, "dimension": 3, "row_count": 2, "loaded": True,
                "fields": ["id", "doc_id", "content", "vector", "title", "url", "page"]}

    def ensure_collection(self, client, name, dimension) -> dict:
        return {"collection": name, "created": False, "index_created": False,
                "loaded": True, "dimension": dimension}

    def upsert_chunks(self, client, **kwargs) -> dict:
        self.written[kwargs["document_id"]] = kwargs
        return {"collection": kwargs["collection"], "document_id": kwargs["document_id"],
                "written": len(kwargs["chunks"]), "replace": kwargs.get("replace", False),
                "dimension": len(kwargs["vectors"][0])}

    def delete_chunks(self, client, *, collection, document_id) -> dict:
        return {"collection": collection, "document_id": document_id, "deleted": True}

    def document_chunks(self, client, collection, document_id) -> list[dict]:
        self.listed = (collection, document_id)
        return [{"chunk_id": "doc1-0", "document_id": document_id, "content": "a",
                 "title": "T", "url": None, "page": 4, "chunk_index": 0,
                 "metadata": {"section": "2.1", "chunk_index": 0}}]

    def backfill_metadata(self, client, *, collection, document_id, items) -> dict:
        return {"collection": collection, "requested": len(list(items)), "updated": 1}

    def search(self, client, *, collection, query_vectors, top_k, filter=None,
               radius=None) -> list[dict]:
        return [{
            "chunk_id": "doc1-0", "document_id": "doc1", "content": "hello world",
            "title": "White paper", "url": "minio://test-documents/documents/doc1/a.pdf",
            "page": 12, "chunk_index": 0, "score": 0.87,
            "metadata": {"doc_name": "a.pdf", "section": "3.2", "chunk_index": 0,
                         "embedding_model": "bge-m3", "collection": collection, "extra": {}},
        }][:top_k]


@pytest.fixture()
def vector_server(tmp_path, monkeypatch):
    from rag_store.vector import server as vector_server_module

    store = FakeVectorStore()
    monkeypatch.setattr(vector_server_module, "VectorStore", lambda *a, **k: store)
    settings = settings_for(tmp_path)
    return vector_server_module.build_server(
        settings, AuditLog(settings.audit_database)), store, settings


def test_vector_search_returns_chunk_contract(vector_server) -> None:
    server, _, _ = vector_server
    query = validation.encode_vector([0.1, 0.2, 0.3])

    async def main():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("chunks_search", {
                "collection": "tmp_documents", "query_vector": query, "top_k": 5})

    result = run(main())
    data = payload(result)
    assert data["total"] == 1
    chunk = data["chunks"][0]
    assert set(chunk) >= {"chunk_id", "document_id", "content", "title", "url",
                          "page", "chunk_index", "score", "metadata"}
    assert chunk["page"] == 12
    assert chunk["metadata"]["section"] == "3.2"
    assert data["query"] == {"collection": "tmp_documents", "top_k": 5,
                             "filter": None, "radius": None}


def test_vector_upsert_decodes_base64_vectors(vector_server) -> None:
    server, store, _ = vector_server
    vectors = [validation.encode_vector([0.1, 0.2, 0.3]),
               validation.encode_vector([0.4, 0.5, 0.6])]

    async def main():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("chunks_upsert", {
                "collection": "tmp_documents", "document_id": "doc1",
                "chunks": ["a", "b"], "vectors": vectors,
                "title": "T", "url": "minio://b/k", "page": 3})

    data = payload(run(main()))
    assert data["written"] == 2
    assert store.written["doc1"]["vectors"][0] == pytest.approx([0.1, 0.2, 0.3], abs=1e-6)


def test_vector_rejects_bad_input_with_tool_error(vector_server) -> None:
    server, _, _ = vector_server

    async def main():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("chunks_search", {
                "collection": "bad-name", "query_vector": "x", "top_k": 5})

    # An anticipated failure is a tool *result* with `is_error=True`, not an
    # exception: MCP keeps the call successful at the protocol level.
    result = run(main())
    assert result.is_error is True


def test_vector_tool_error_is_flagged_on_the_wire(vector_server) -> None:
    """Without raise_exceptions the failure still arrives as `is_error=True`."""
    server, _, _ = vector_server

    async def main():
        async with Client(server) as client:
            return await client.call_tool("chunks_search", {
                "collection": "bad-name", "query_vector": "x", "top_k": 5})

    result = run(main())
    assert result.is_error is True
    assert "collection" in result.content[0].text


def test_vector_scopes_are_enforced(vector_server, monkeypatch) -> None:
    server, _, settings = vector_server
    query = validation.encode_vector([0.1, 0.2, 0.3])

    from rag_store.sdk import auth

    class ReadOnlyToken:
        client_id = "reader"
        subject = "reader"
        scopes = ["rag:read"]

    monkeypatch.setattr(auth, "get_access_token", lambda: ReadOnlyToken())

    async def main():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("chunks_upsert", {
                "collection": "tmp_documents", "document_id": "doc1",
                "chunks": ["a"], "vectors": [query]})

    with pytest.raises(BaseExceptionGroup) as caught:
        run(main())
    errors = [e for e in flattened(caught.value) if isinstance(e, MCPError)]
    assert errors and "rag:write" in errors[0].message


def test_vector_backend_down_is_an_audited_tool_error(tmp_path, monkeypatch) -> None:
    """An unreachable Milvus must fail as `is_error`, not as a crash or a hang."""
    from rag_store.vector import server as vector_server_module
    from rag_store.vector.service import VectorStoreError

    class DownStore(FakeVectorStore):
        def client(self, **kwargs):
            raise VectorStoreError("Fail connecting to server")

    monkeypatch.setattr(vector_server_module, "VectorStore", lambda *a, **k: DownStore())
    settings = settings_for(tmp_path)
    server = vector_server_module.build_server(settings, AuditLog(settings.audit_database))

    async def main():
        async with Client(server) as client:
            return await client.call_tool("collections_list", {})

    result = run(main())
    assert result.is_error is True
    assert "Fail connecting" in result.content[0].text

    conn = sqlite3.connect(settings.audit_database)
    status = conn.execute(
        "SELECT status FROM audit_log WHERE tool='collections_list'").fetchone()[0]
    conn.close()
    assert status == "error"


def test_audit_records_every_call(vector_server) -> None:
    server, _, settings = vector_server

    async def main():
        async with Client(server, raise_exceptions=True) as client:
            await client.call_tool("health", {})
            await client.call_tool("collection_describe", {"collection": "tmp_documents"})

    run(main())
    conn = sqlite3.connect(settings.audit_database)
    rows = conn.execute("SELECT server, tool, status FROM audit_log ORDER BY id").fetchall()
    conn.close()
    assert ("vector", "health", "ok") in rows
    assert ("vector", "collection_describe", "ok") in rows


def test_metrics_count_denied_and_errors(vector_server, monkeypatch) -> None:
    """The shared SDK must expose what operators need on /metrics."""
    from rag_store.sdk import metrics

    server, _, _ = vector_server
    query = validation.encode_vector([0.1, 0.2, 0.3])

    async def main():
        async with Client(server) as client:
            await client.call_tool("health", {})
            await client.call_tool("chunks_search", {
                "collection": "bad-name", "query_vector": query, "top_k": 3})

    run(main())
    text = metrics.render().decode()
    assert 'rag_store_tool_calls_total{server="vector",status="ok",tool="health"}' in text
    assert 'rag_store_tool_calls_total{server="vector",status="error",tool="chunks_search"}' in text
    assert "rag_store_tool_latency_seconds_count" in text


def test_vector_upsert_accepts_per_chunk_provenance(vector_server) -> None:
    """A chunk from page 12 must not be labelled with the document's page."""
    server, store, _ = vector_server
    vectors = [validation.encode_vector([0.1, 0.2, 0.3]),
               validation.encode_vector([0.4, 0.5, 0.6])]

    async def main():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("chunks_upsert", {
                "collection": "tmp_documents", "document_id": "doc1",
                "chunks": ["a", "b"], "vectors": vectors, "page": 99,
                "pages": [1, 2], "sections": ["Intro", "Methods"]})

    data = payload(run(main()))
    assert data["written"] == 2
    written = store.written["doc1"]
    # The service receives per-chunk lists; the page fallback is the caller's
    # document-wide value and is only used when the lists are absent.
    assert written["pages"] == [1, 2]
    assert written["sections"] == ["Intro", "Methods"]


def test_vector_upsert_rejects_mismatched_provenance(vector_server) -> None:
    server, store, _ = vector_server
    vectors = [validation.encode_vector([0.1, 0.2, 0.3])]

    async def main():
        async with Client(server) as client:
            return await client.call_tool("chunks_upsert", {
                "collection": "tmp_documents", "document_id": "doc1",
                "chunks": ["a"], "vectors": vectors, "pages": [1, 2]})

    assert run(main()).is_error is True
    assert "doc1" not in store.written


def test_vector_chunks_list_returns_stored_provenance(vector_server) -> None:
    server, store, _ = vector_server

    async def main():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("chunks_list", {
                "collection": "tmp_documents", "document_id": "doc1"})

    data = payload(run(main()))
    assert data["count"] == 1
    assert data["chunks"][0]["page"] == 4
    assert data["chunks"][0]["metadata"]["section"] == "2.1"
    assert store.listed == ("tmp_documents", "doc1")
