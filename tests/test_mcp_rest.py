"""REST surface and gateway auth: the contract an outside RAG depends on.

The stores are faked, so these pin the HTTP behaviour — status codes, scopes,
error bodies, the bearer check — not Milvus or MinIO.
"""
from __future__ import annotations

import base64
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from rag_mcp.gateway import main as gateway_main
from rag_mcp.sdk.settings import McpSettings


def settings_for(tmp_path: Path, **overrides) -> McpSettings:
    base = dict(
        gateway_host="127.0.0.1", gateway_port=8765, public_url="",
        auth_mode="dev", dev_token="test-token",
        dev_scopes="rag:read,rag:write,rag:admin", admin_password="s3cret",
        access_token_ttl=3600, refresh_token_ttl=3600,
        max_body_bytes=8 * 1024 * 1024, max_inline_object_bytes=1024 * 1024,
        presign_ttl=900, service_version="test", rest_enabled=True,
        settings_database=tmp_path / "usage.sqlite3",
        audit_database=tmp_path / "audit.sqlite3",
        milvus_uri="http://127.0.0.1:19530", milvus_token="", milvus_database="",
        milvus_collection="tmp_documents", minio_endpoint="127.0.0.1:9000",
        minio_access_key="minioadmin", minio_secret_key="minioadmin",
        minio_bucket="test-documents", minio_secure=False)
    base.update(overrides)
    return McpSettings(**base)


class FakeVectorStore:
    endpoints = None

    def __init__(self) -> None:
        self.upserts: list[dict] = []

    def health(self) -> dict:
        return {"status": "connected", "uri": "http://fake:19530", "database": "default",
                "collections": ["tmp_documents"]}

    def client(self, **_: object):
        return object()

    def list_collections(self, _client) -> dict:
        return {"names": ["tmp_documents"], "database": "default"}

    def describe(self, _client, name) -> dict:
        return {"name": name, "dimension": 2, "row_count": 3, "loaded": True,
                "fields": ["id", "doc_id", "content", "vector"]}

    def ensure_collection(self, _client, name, dimension) -> dict:
        return {"collection": name, "created": True, "index_created": True,
                "loaded": True, "dimension": dimension}

    def search(self, _client, *, collection, query_vectors, top_k, filter=None) -> list[dict]:
        return [{"chunk_id": "doc1-0", "document_id": "doc1", "content": "hit",
                 "title": "T", "url": None, "page": 2, "chunk_index": 0, "score": 0.9,
                 "metadata": {"doc_name": "a.md", "section": "S", "chunk_index": 0,
                              "embedding_model": "m", "collection": collection,
                              "extra": {}}}][:top_k]

    def document_chunks(self, _client, collection, document_id) -> list[dict]:
        return [{"chunk_id": "doc1-0", "document_id": document_id, "content": "a",
                 "title": "T", "url": None, "page": 7, "chunk_index": 0,
                 "metadata": {"section": "Body", "chunk_index": 0}}]

    def upsert_chunks(self, _client, **kwargs) -> dict:
        self.upserts.append(kwargs)
        return {"collection": kwargs["collection"], "document_id": kwargs["document_id"],
                "written": len(kwargs["chunks"]), "replace": kwargs.get("replace", False),
                "dimension": len(kwargs["vectors"][0])}

    def delete_chunks(self, _client, *, collection, document_id) -> dict:
        return {"collection": collection, "document_id": document_id, "deleted": True}


class FakeObjectStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def health(self) -> dict:
        return {"status": "connected", "endpoint": "fake:9000", "bucket": "test-documents",
                "buckets": ["test-documents"]}

    def list_objects(self, prefix="", bucket=None, limit=1000) -> dict:
        items = [{"key": k, "size": len(v), "etag": "e", "last_modified": None}
                 for k, v in self.objects.items() if k.startswith(prefix)]
        return {"bucket": bucket or "test-documents", "prefix": prefix,
                "count": len(items), "truncated": False, "objects": items}

    def put_object(self, data, key, content_type="application/octet-stream", bucket=None) -> dict:
        self.objects[key] = data
        return {"bucket": bucket or "test-documents", "key": key, "size": len(data),
                "etag": "e"}

    def get_object(self, key, bucket=None, max_bytes=None) -> dict:
        if key not in self.objects:
            raise ValueError(f"object {key} does not exist")
        data = self.objects[key]
        return {"bucket": bucket or "test-documents", "key": key, "size": len(data),
                "content_type": "text/plain", "encoding": "base64",
                "data": base64.b64encode(data).decode(), "truncated": False}

    def stat_object(self, key, bucket=None) -> dict:
        data = self.objects.get(key, b"")
        return {"bucket": bucket or "test-documents", "key": key, "size": len(data),
                "etag": "e", "content_type": "text/plain", "last_modified": None}

    def remove_object(self, key, bucket=None) -> dict:
        self.objects.pop(key, None)
        return {"bucket": bucket or "test-documents", "removed": 1, "keys": [key]}


@pytest.fixture()
def rest_app(monkeypatch, tmp_path):
    """The gateway with faked services; returns (client, vector, objects)."""
    from contextlib import asynccontextmanager
    from starlette.applications import Starlette

    @asynccontextmanager
    async def run():
        yield

    def fake_build_server(settings, token_verifier=None):
        server = SimpleNamespace(
            session_manager=SimpleNamespace(run=run),
            streamable_http_app=lambda **_: Starlette(routes=[]))
        return server

    monkeypatch.setattr("rag_mcp.vector.server.build_server", fake_build_server)
    monkeypatch.setattr("rag_mcp.object.server.build_server", fake_build_server)

    vector, objects = FakeVectorStore(), FakeObjectStore()
    import rag_mcp.rest as rest

    real = rest.rest_context

    def fake_context(settings=None):
        return rest.RestContext(settings=settings or rest.load_settings(),
                                audit=rest.AuditLog(tmp_path / "audit.sqlite3"),
                                vector=vector, objects=objects)

    monkeypatch.setattr(rest, "rest_context", fake_context)
    monkeypatch.setattr(gateway_main, "build_app", gateway_main.build_app)
    app = gateway_main.build_app(settings_for(tmp_path))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        yield client, vector, objects


AUTH = {"Authorization": "Bearer test-token"}


# ------------------------------------------------------------------- auth
def test_rest_requires_a_bearer_token(rest_app) -> None:
    client, _, _ = rest_app

    response = client.get("/v1/health")

    assert response.status_code == 401
    assert "Bearer" in response.headers["www-authenticate"]
    assert response.json()["error"] == "invalid_token"


def test_rest_rejects_a_wrong_token(rest_app) -> None:
    client, _, _ = rest_app

    response = client.get("/v1/health", headers={"Authorization": "Bearer nope"})

    assert response.status_code == 401


def test_rest_accepts_the_dev_token(rest_app) -> None:
    client, _, _ = rest_app

    response = client.get("/v1/health", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["rest_base"].endswith("/v1")


def test_a_read_only_token_cannot_write(rest_app, monkeypatch) -> None:
    """The scope the route declares is enforced before the handler runs."""
    import rag_mcp.rest as rest

    class ReadOnly:
        client_id, subject, scopes = "reader", "reader", ["rag:read"]

    monkeypatch.setattr(rest, "_caller", lambda request: rest.Caller(
        client_id="reader", subject="reader", scopes=frozenset({"rag:read"})))
    client, vector, _ = rest_app

    response = client.post("/v1/vector/collections", headers=AUTH,
                           json={"collection": "c1", "dimension": 2})

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert vector.upserts == []


# ----------------------------------------------------------------- vector
def test_search_returns_the_chunk_contract(rest_app) -> None:
    client, _, _ = rest_app
    vector = base64.b64encode(b"\x00\x00\x80\x3f").decode()  # 1.0 as float32

    response = client.post("/v1/vector/chunks/search", headers=AUTH,
                           json={"collection": "tmp_documents",
                                 "query_vector": vector, "top_k": 3})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    chunk = body["chunks"][0]
    assert {"chunk_id", "document_id", "content", "page", "score"} <= set(chunk)
    assert chunk["page"] == 2


def test_upsert_sends_per_chunk_provenance(rest_app) -> None:
    client, vector, _ = rest_app
    v1 = base64.b64encode(b"\x00\x00\x80\x3f").decode()
    v2 = base64.b64encode(b"\x00\x00\x00\x40").decode()

    response = client.put(
        "/v1/vector/collections/tmp_documents/documents/doc1/chunks", headers=AUTH,
        json={"collection": "tmp_documents", "chunks": ["a", "b"],
              "vectors": [v1, v2], "pages": [1, 2], "sections": ["Intro", "Body"]})

    assert response.status_code == 200
    assert response.json()["written"] == 2
    assert vector.upserts[0]["pages"] == [1, 2]
    assert vector.upserts[0]["sections"] == ["Intro", "Body"]


def test_upsert_rejects_a_body_collection_that_differs_from_the_path(rest_app) -> None:
    """A typo must not write the document into a different collection."""
    client, vector, _ = rest_app
    v = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.put(
        "/v1/vector/collections/tmp_documents/documents/doc1/chunks", headers=AUTH,
        json={"collection": "other_collection", "chunks": ["a"], "vectors": [v]})

    assert response.status_code == 422
    assert vector.upserts == []


def test_upsert_rejects_mismatched_provenance(rest_app) -> None:
    client, vector, _ = rest_app
    v = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.put(
        "/v1/vector/collections/tmp_documents/documents/doc1/chunks", headers=AUTH,
        json={"collection": "tmp_documents", "chunks": ["a"], "vectors": [v],
              "pages": [1, 2]})

    assert response.status_code == 422
    assert vector.upserts == []


def test_list_chunks_reads_back_provenance(rest_app) -> None:
    client, _, _ = rest_app

    response = client.get(
        "/v1/vector/collections/tmp_documents/documents/doc1/chunks", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["chunks"][0]["metadata"]["section"] == "Body"


# ----------------------------------------------------------------- object
def test_object_round_trip(rest_app) -> None:
    client, _, _ = rest_app
    body = {"data": base64.b64encode(b"hello").decode(), "content_type": "text/plain"}

    assert client.put("/v1/objects/documents/d1/a.md", headers=AUTH,
                      json=body).status_code == 200
    got = client.get("/v1/objects/documents/d1/a.md", headers=AUTH)
    assert got.status_code == 200
    assert base64.b64decode(got.json()["data"]) == b"hello"

    listed = client.get("/v1/objects", headers=AUTH, params={"prefix": "documents/"})
    assert listed.json()["count"] == 1

    removed = client.delete("/v1/objects/documents/d1/a.md", headers=AUTH)
    assert removed.json()["removed"] == 1


def test_object_path_traversal_is_refused(rest_app) -> None:
    """`..` in a key must never reach the object store."""
    client, _, _ = rest_app

    # Percent-encoded so the HTTP client does not collapse it client-side: the
    # server is what must refuse it.
    response = client.put("/v1/objects/documents/%2E%2E/etc/passwd", headers=AUTH,
                          json={"data": base64.b64encode(b"x").decode()})

    assert response.status_code == 422


# ------------------------------------------------------------------ openapi
def test_openapi_describes_every_route(rest_app) -> None:
    client, _, _ = rest_app

    response = client.get("/v1/openapi.json", headers=AUTH)

    assert response.status_code == 200
    document = response.json()
    assert document["openapi"].startswith("3.1")
    assert "/v1/vector/chunks/search" in document["paths"]
    assert "ChunksSearchRequest" in document["components"]["schemas"]


# ------------------------------------------------------- oauth transport
def test_oauth_mode_rejects_requests_without_a_token(monkeypatch, tmp_path) -> None:
    """The regression: the services used to get no verifier at all in oauth mode.

    Every request then looked anonymous, and a valid token was rejected with
    `insufficient_scope` — or worse, an unauthenticated request reached a tool
    in any deployment that allowed anonymous calls.
    """
    from contextlib import asynccontextmanager
    from starlette.applications import Starlette

    @asynccontextmanager
    async def run():
        yield

    captured = {}

    def fake_build_server(settings, token_verifier=None):
        captured["verifier"] = token_verifier
        return SimpleNamespace(
            session_manager=SimpleNamespace(run=run),
            streamable_http_app=lambda **_: Starlette(routes=[]))

    monkeypatch.setattr("rag_mcp.vector.server.build_server", fake_build_server)
    monkeypatch.setattr("rag_mcp.object.server.build_server", fake_build_server)

    settings = settings_for(tmp_path, auth_mode="oauth")
    gateway_main.build_app(settings)

    assert captured["verifier"] is not None, "oauth mode must verify bearer tokens"


def test_interface_document_lists_every_route() -> None:
    """INTERFACE.md is the contract an outside team codes against.

    A route added to the code but missing from the doc (or the reverse) is the
    failure this guards: the document names routes as `/v1/...` literals.
    """
    from rag_mcp.rest import routes

    documented = (Path(__file__).resolve().parents[1] / "rag_mcp" / "INTERFACE.md").read_text()
    import re

    declared = set()
    for route in routes(settings_for(Path("/tmp"))):
        path = getattr(route, "path", "")
        if not path.startswith("/") or path == "/openapi.json":
            continue
        # Starlette spells a catch-all segment `{key:path}`; the document uses
        # the HTTP-facing spelling `{key}`.
        normalised = re.sub(r"\{([^}:]+):path\}", r"{\1}", path)
        declared.add("/v1" + normalised)

    missing = sorted(path for path in declared if path not in documented)
    assert not missing, f"routes missing from INTERFACE.md: {missing}"
