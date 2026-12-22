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

from rag_store.gateway import main as gateway_main
from rag_store.sdk.settings import Settings


def settings_for(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        gateway_host="127.0.0.1", gateway_port=8765, public_url="",
        auth_mode="dev", dev_token="test-token",
        dev_scopes="rag:read,rag:write,rag:admin", admin_password="s3cret",
        access_token_ttl=3600, refresh_token_ttl=3600,
        max_body_bytes=8 * 1024 * 1024, max_inline_object_bytes=1024 * 1024,
        presign_ttl=900, service_version="test", rest_enabled=True,
        mcp_enabled=True,
        audit_database=tmp_path / "audit.sqlite3",
        # Pinned empty: `Settings` reads `.env` at import, so a checkout
        # configured for PostgreSQL would otherwise point the test suite at
        # the deployment's own database.
        database_url="", database_schema="ragstore",
        milvus_uri="http://127.0.0.1:19530", milvus_token="", milvus_database="",
        milvus_collection="tmp_documents", minio_endpoint="127.0.0.1:9000",
        minio_access_key="minioadmin", minio_secret_key="minioadmin",
        minio_bucket="test-documents", minio_secure=False,
        neo4j_uri="bolt://127.0.0.1:7687", neo4j_user="neo4j",
        neo4j_password="pw", neo4j_database="neo4j", neo4j_workspace="")
    base.update(overrides)
    return Settings(**base)


class FakeVectorStore:
    endpoints = None

    def __init__(self) -> None:
        self.upserts: list[dict] = []
        self.dropped: list[str] = []
        # Which database the gateway asked for; a test can assert that the
        # grant check and the store agree on one spelling.
        self.last_database: str | None = None

    def health(self) -> dict:
        return {"status": "connected", "uri": "http://fake:19530", "database": "default",
                "collections": ["tmp_documents"]}

    def client(self, **kwargs: object):
        self.last_database = kwargs.get("database")  # type: ignore[assignment]
        return object()

    def list_collections(self, _client) -> dict:
        return {"names": ["tmp_documents"], "database": "default"}

    def describe(self, _client, name) -> dict:
        return {"name": name, "dimension": 2, "row_count": 3, "loaded": True,
                "fields": ["id", "doc_id", "content", "vector"]}

    def ensure_collection(self, _client, name, dimension) -> dict:
        return {"collection": name, "created": True, "index_created": True,
                "loaded": True, "dimension": dimension}

    def search(self, _client, *, collection, query_vectors, top_k, filter=None,
               radius=None) -> list[dict]:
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

    def drop_collection(self, _client, name) -> dict:
        self.dropped.append(name)
        return {"collection": name, "dropped": True}


class FakeObjectStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.last_bucket: str | None = None
        # Buckets exist only once `BucketNotFound`'s gate is satisfied: a write
        # must not create one, so `put_object` checks this set rather than
        # calling anything that could.
        self.buckets: set[str] = {"test-documents", "other-bucket"}

    def health(self) -> dict:
        return {"status": "connected", "endpoint": "fake:9000", "bucket": "test-documents",
                "buckets": sorted(self.buckets)}

    def list_objects(self, prefix="", bucket=None, limit=1000) -> dict:
        items = [{"key": k, "size": len(v), "etag": "e", "last_modified": None}
                 for k, v in self.objects.items() if k.startswith(prefix)]
        return {"bucket": bucket or "test-documents", "prefix": prefix,
                "count": len(items), "truncated": False, "objects": items}

    def put_object(self, data, key, content_type="application/octet-stream", bucket=None) -> dict:
        from rag_store.object.service import BucketNotFound

        name = bucket or "test-documents"
        if name not in self.buckets:
            raise BucketNotFound(name)
        self.last_bucket = bucket
        self.objects[key] = data
        return {"bucket": name, "key": key, "size": len(data),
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
        # Mirrors the real store: a missing key reports 0, not a hopeful 1.
        existed = self.objects.pop(key, None) is not None
        return {"bucket": bucket or "test-documents",
                "removed": 1 if existed else 0,
                "keys": [key] if existed else []}

    def ensure_bucket(self, bucket=None) -> tuple[dict, bool]:
        """Returns (bucket info, created) — the store's own contract."""
        name = bucket or "test-documents"
        created = name not in self.buckets
        self.buckets.add(name)
        return {"bucket": name, "created": created}, created


class FakeGraphStore:
    """Stands in for Neo4j: the REST layer is what these tests pin."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.edges: list[dict] = []

    def health(self) -> dict:
        return {"status": "connected", "uri": "bolt://fake:7687", "database": "neo4j",
                "workspace": "base", "node_count": len(self.nodes),
                "edge_count": len(self.edges), "error": None}

    def get_node(self, entity_id, *, database=None):
        return self.nodes.get(entity_id)

    def list_nodes(self, entity_type="", limit=100, cursor="", database=None):
        items = sorted(self.nodes.values(), key=lambda n: n["entity_id"])
        if entity_type:
            items = [n for n in items if n.get("entity_type") == entity_type]
        if cursor:
            items = [n for n in items if n["entity_id"] > cursor]
        page = items[:limit]
        return {"workspace": "base", "count": len(page),
                "truncated": len(items) > limit, "next_cursor": None,
                "nodes": page}

    def list_edges(self, limit=100, cursor="", database=None):
        page = self.edges[:limit]
        return {"workspace": "base", "count": len(page),
                "truncated": len(self.edges) > limit, "next_cursor": None,
                "edges": page}

    def neighbors(self, entity_id, *, limit=100, database=None):
        out = [{"neighbor": e["target"] if e["source"] == entity_id else e["source"],
                "direction": "out" if e["source"] == entity_id else "in",
                "edge": e}
               for e in self.edges if entity_id in (e["source"], e["target"])][:limit]
        return {"workspace": "base", "entity_id": entity_id, "count": len(out),
                "truncated": False, "neighbors": out}

    def subgraph(self, entity_id, *, depth=1, limit=200, database=None):
        neighbor_ids = {e["target"] if e["source"] == entity_id else e["source"]
                        for e in self.edges if entity_id in (e["source"], e["target"])}
        nodes = [self.nodes[i] for i in ({entity_id} | neighbor_ids) if i in self.nodes]
        edges = [e for e in self.edges
                 if e["source"] in {n["entity_id"] for n in nodes}
                 and e["target"] in {n["entity_id"] for n in nodes}]
        return {"workspace": "base", "entity_id": entity_id, "depth": depth,
                "nodes": nodes, "edges": edges, "truncated": False}

    def search(self, query, *, limit=20, database=None):
        hits = [{"entity_id": n["entity_id"], "score": 1.0,
                 "entity_type": n.get("entity_type", ""),
                 "description": n.get("description", "")}
                for n in self.nodes.values()
                if query.lower() in n["entity_id"].lower()][:limit]
        return {"workspace": "base", "query": query, "total": len(hits),
                "truncated": False, "hits": hits}

    def upsert_nodes(self, nodes, *, database=None):
        for node in nodes:
            existing = self.nodes.get(node["entity_id"], {})
            merged = {**existing, **node}
            merged.setdefault("extra", {})
            self.nodes[node["entity_id"]] = merged
        return len(nodes)

    def upsert_edges(self, edges, *, database=None):
        self.edges.extend(edges)
        return len(edges)

    def delete_node(self, entity_id, *, database=None):
        existed = self.nodes.pop(entity_id, None) is not None
        self.edges = [e for e in self.edges
                      if entity_id not in (e["source"], e["target"])]
        return 1 if existed else 0

    def delete_edge(self, source, target, *, database=None):
        # Undirected, like the real store: the pair is one relationship from
        # either end.
        pair = {source, target}
        before = len(self.edges)
        self.edges = [e for e in self.edges
                      if {e["source"], e["target"]} != pair]
        return before - len(self.edges)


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

    monkeypatch.setattr("rag_store.vector.server.build_server", fake_build_server)
    monkeypatch.setattr("rag_store.object.server.build_server", fake_build_server)

    vector, objects, graph = FakeVectorStore(), FakeObjectStore(), FakeGraphStore()
    import rag_store.rest as rest

    # Seed the trail so the audit endpoint has something to page through; it is
    # the same table every routed call writes to.
    audit = rest.AuditLog(tmp_path / "audit.sqlite3")
    for server, tool, status in (("object", "object_put", "ok"),
                                 ("object", "object_get", "error"),
                                 ("graph", "graph_search", "ok")):
        audit.record(server=server, tool=tool, status=status, latency_ms=10,
                     client_id="dev", subject="dev",
                     error="object does not exist" if status == "error" else "")

    def fake_context(settings=None):
        return rest.RestContext(settings=settings or rest.load_settings(),
                                audit=rest.AuditLog(tmp_path / "audit.sqlite3"),
                                vector=vector, objects=objects, graph=graph)

    monkeypatch.setattr(rest, "rest_context", fake_context)
    monkeypatch.setattr(gateway_main, "build_app", gateway_main.build_app)
    app = gateway_main.build_app(settings_for(tmp_path))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        yield client, vector, objects, graph


AUTH = {"Authorization": "Bearer test-token"}


# ------------------------------------------------------------------- auth
def test_rest_requires_a_bearer_token(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/health")

    assert response.status_code == 401
    assert "Bearer" in response.headers["www-authenticate"]
    body = response.json()
    assert body["error"] == "invalid_token"
    # B4: the 401 body is the same `ErrorBody` the rest of `/v1` uses, so a
    # client needs one parser (`message`) instead of an OAuth branch that reads
    # `error_description`.
    assert body["message"] == "Authentication required"
    assert "error_description" not in body
    assert set(body) == {"error", "message", "detail"}


def test_rest_rejects_a_wrong_token(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/health", headers={"Authorization": "Bearer nope"})

    assert response.status_code == 401


def test_rest_accepts_the_dev_token(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/health", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["rest_base"].endswith("/v1")


def test_a_read_only_token_cannot_write(rest_app, monkeypatch) -> None:
    """The scope the route declares is enforced before the handler runs."""
    import rag_store.rest as rest

    class ReadOnly:
        client_id, subject, scopes = "reader", "reader", ["rag:read"]

    monkeypatch.setattr(rest, "_caller", lambda request: rest.Caller(
        client_id="reader", subject="reader", scopes=frozenset({"rag:read"})))
    client, vector, *_ = rest_app

    response = client.post("/v1/vector/collections", headers=AUTH,
                           json={"collection": "c1", "dimension": 2})

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert vector.upserts == []


# ----------------------------------------------------------------- vector
def test_search_returns_the_chunk_contract(rest_app) -> None:
    client, *_ = rest_app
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
    client, vector, *_ = rest_app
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
    client, vector, *_ = rest_app
    v = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.put(
        "/v1/vector/collections/tmp_documents/documents/doc1/chunks", headers=AUTH,
        json={"collection": "other_collection", "chunks": ["a"], "vectors": [v]})

    assert response.status_code == 422
    assert vector.upserts == []


def test_upsert_rejects_mismatched_provenance(rest_app) -> None:
    client, vector, *_ = rest_app
    v = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.put(
        "/v1/vector/collections/tmp_documents/documents/doc1/chunks", headers=AUTH,
        json={"collection": "tmp_documents", "chunks": ["a"], "vectors": [v],
              "pages": [1, 2]})

    assert response.status_code == 422
    assert vector.upserts == []


def test_list_chunks_reads_back_provenance(rest_app) -> None:
    client, *_ = rest_app

    response = client.get(
        "/v1/vector/collections/tmp_documents/documents/doc1/chunks", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["chunks"][0]["metadata"]["section"] == "Body"


# ----------------------------------------------------------------- object
def test_object_round_trip(rest_app) -> None:
    client, *_ = rest_app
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
    client, *_ = rest_app

    # Percent-encoded so the HTTP client does not collapse it client-side: the
    # server is what must refuse it.
    response = client.put("/v1/objects/documents/%2E%2E/etc/passwd", headers=AUTH,
                          json={"data": base64.b64encode(b"x").decode()})

    assert response.status_code == 422


def test_object_key_accepts_real_file_names(rest_app) -> None:
    """B1: a Chinese / spaced / parenthesised name must be storable.

    The old `[A-Za-z0-9._/-]` allowlist rejected every non-ASCII file name, so
    a Chinese document could not be uploaded at all — the client had to
    base64url the name into an unreadable key. S3 accepts any UTF-8 key, and so
    must the gateway.
    """
    client, _vector, objects, _graph = rest_app

    for key in ("documents/d1/报告.pdf", "documents/d1/my report.pdf",
                "documents/d1/report(v2).pdf", "documents/d1/a#b&c.md"):
        # Quoted the way a real client must quote it: `#` and a space are not
        # legal raw in a path, so the *client* encodes them and the gateway
        # decodes back to the original name. A 200 here is the point of B1.
        from urllib.parse import quote

        response = client.put(f"/v1/objects/{quote(key)}", headers=AUTH,
                              json={"data": base64.b64encode(b"x").decode()})
        assert response.status_code == 200, key
        assert key in objects.objects, key


def test_object_key_still_refuses_traversal_and_leading_slash(rest_app) -> None:
    """Widening the allowlist must not widen the path-traversal guard."""
    from rag_store.sdk import validation

    for key in ("documents/../secret", "a/./b", "/abs/path", "a\x00b", "a\tb"):
        with pytest.raises(validation.ValidationFailure):
            validation.object_key(key)

    with pytest.raises(validation.ValidationFailure):
        validation.object_prefix("")


def test_object_put_honours_the_bucket_parameter(rest_app) -> None:
    """B2: `?bucket=` on PUT used to be silently dropped.

    Every other object route read it, so a client following the convention wrote
    into the default bucket and the response still named the bucket it asked
    for. The write must land where the caller said.
    """
    client, _vector, objects, _graph = rest_app

    response = client.put("/v1/objects/probe/x.txt?bucket=other-bucket", headers=AUTH,
                          json={"data": base64.b64encode(b"hi").decode()})

    assert response.status_code == 200
    assert response.json()["bucket"] == "other-bucket"
    assert objects.last_bucket == "other-bucket"


def test_object_put_into_a_missing_bucket_is_404_and_creates_nothing(rest_app) -> None:
    """A write never creates a bucket.

    Writes used to call `ensure_bucket`, so a mistyped `?bucket=` silently
    created a new bucket and scattered objects into one nobody listed. The
    write must be refused, and the bucket list must be unchanged.
    """
    client, _vector, objects, _graph = rest_app
    before = set(objects.buckets)

    response = client.put("/v1/objects/probe/x.txt?bucket=typo-bucket", headers=AUTH,
                          json={"data": base64.b64encode(b"hi").decode()})

    assert response.status_code == 404
    body = response.json()
    assert body["error"] == "not_found"
    assert "typo-bucket" in body["message"]
    assert "does not exist" in body["message"]
    assert set(objects.buckets) == before
    assert "probe/x.txt" not in objects.objects


def test_object_put_into_an_existing_bucket_still_works(rest_app) -> None:
    """The gate must not break the normal path."""
    client, _vector, objects, _graph = rest_app

    response = client.put("/v1/objects/probe/x.txt?bucket=other-bucket", headers=AUTH,
                          json={"data": base64.b64encode(b"hi").decode()})

    assert response.status_code == 200
    assert response.json()["bucket"] == "other-bucket"
    assert objects.last_bucket == "other-bucket"


def test_object_openapi_documents_the_bucket_parameter(rest_app) -> None:
    """The document and the implementation must agree on `?bucket=`."""
    client, *_ = rest_app

    document = client.get("/v1/openapi.json", headers=AUTH).json()
    for operation in ("put", "get", "head", "delete"):
        params = document["paths"]["/v1/objects/{key}"][operation]["parameters"]
        assert any(p["name"] == "bucket" for p in params), operation
    presign = document["paths"]["/v1/objects/{key}/presign"]["post"]["parameters"]
    assert any(p["name"] == "bucket" for p in presign)


def test_object_get_returns_404_for_a_missing_key(rest_app) -> None:
    """A missing object is the caller's answer, not an upstream failure."""
    from rag_store.object.service import ObjectNotFound

    client, _vector, objects, _graph = rest_app

    def raise_not_found(key, bucket=None, max_bytes=None):
        raise ObjectNotFound(f"object {key} does not exist")

    objects.get_object = raise_not_found
    response = client.get("/v1/objects/documents/d1/missing.md", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_object_get_returns_413_with_a_presign_hint(rest_app) -> None:
    """B3: "too large" is not a bad parameter, and the caller needs a way out.

    It used to surface as 502 `upstream_error` with an MCP-only hint
    (`presign_get`), leaving a REST client with no discoverable next step.
    """
    from rag_store.object.service import ObjectTooLarge

    client, _vector, objects, _graph = rest_app

    def raise_too_large(key, bucket=None, max_bytes=None):
        raise ObjectTooLarge(key, 2_000_000, 1_000_000)

    objects.get_object = raise_too_large
    response = client.get("/v1/objects/documents/d1/big.pdf", headers=AUTH)

    assert response.status_code == 413
    body = response.json()
    assert body["error"] == "payload_too_large"
    assert body["detail"]["size"] == 2_000_000
    assert body["detail"]["presign_endpoint"] == "/v1/objects/documents/d1/big.pdf/presign"


def test_unknown_v1_path_returns_an_error_body(rest_app) -> None:
    """B8: unknown routes must be JSON, not `text/plain` "Not Found".

    A generated client calls `.json()` on every response; plain text makes it
    raise a parse error instead of reporting a 404.
    """
    client, *_ = rest_app

    response = client.get("/v1/vector/nope", headers=AUTH)

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"] == "not_found"


def test_collection_drop_removes_it_and_404s_when_absent(rest_app) -> None:
    """B7: cleanup without reaching past the gateway for pymilvus."""
    client, vector, *_ = rest_app

    dropped = client.delete("/v1/vector/collections/tmp_documents", headers=AUTH)
    assert dropped.status_code == 200
    assert dropped.json() == {"collection": "tmp_documents", "dropped": True}
    assert vector.dropped == ["tmp_documents"]


def test_collection_drop_returns_404_for_a_missing_collection(rest_app) -> None:
    """A mistyped drop is a 404, matching the document's error table."""
    from rag_store.vector.service import CollectionNotFound

    client, vector, *_ = rest_app

    def raise_not_found(_client, name):
        raise CollectionNotFound(f"collection {name!r} does not exist")

    vector.drop_collection = raise_not_found
    response = client.delete("/v1/vector/collections/typo", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


# ------------------------------------------------------------------ audit
def test_audit_lists_newest_first(rest_app) -> None:
    """The operator's question is "what just happened", so newest comes first."""
    client, *_ = rest_app

    response = client.get("/v1/audit", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 3
    assert [e["tool"] for e in body["entries"]] == [
        "graph_search", "object_get", "object_put"]


def test_audit_filters_by_status_and_server(rest_app) -> None:
    client, *_ = rest_app

    errors = client.get("/v1/audit", headers=AUTH, params={"status": "error"}).json()
    objects = client.get("/v1/audit", headers=AUTH, params={"server": "object"}).json()

    assert [e["tool"] for e in errors["entries"]] == ["object_get"]
    assert {e["server"] for e in objects["entries"]} == {"object"}


def test_audit_never_returns_the_detail_column(rest_app) -> None:
    """`detail` can hold caller data; the trail records events, not payloads."""
    client, *_ = rest_app

    body = client.get("/v1/audit", headers=AUTH).json()

    assert body["entries"]
    assert all("detail" in entry for entry in body["entries"]) is False
    assert set(body["entries"][0]) == {
        "id", "created_at", "request_id", "server", "tool", "client_id",
        "subject", "scope", "target", "status", "latency_ms", "bytes_in",
        "bytes_out", "error"}


def test_audit_requires_the_admin_scope(rest_app, monkeypatch) -> None:
    """A read-only token must not be able to enumerate every caller's identity."""
    import rag_store.rest as rest

    def read_only(_request):
        return rest.Caller(client_id="reader", subject="reader",
                           scopes=frozenset({"rag:read"}))

    monkeypatch.setattr(rest, "_caller", read_only)
    client, *_ = rest_app

    response = client.get("/v1/audit", headers=AUTH)

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"


# ------------------------------------------------- C1: key limits by bytes
def test_a_key_over_the_segment_byte_limit_is_rejected() -> None:
    """300 Chinese characters is 900 bytes: under 1024 chars, over 255 bytes.

    Counting characters let this through to MinIO, which rejected it with a
    message that echoed the whole key.
    """
    from rag_store.sdk import validation

    with pytest.raises(validation.ValidationFailure) as caught:
        validation.object_key("报" * 300)

    assert "255 bytes" in str(caught.value)


def test_each_key_segment_is_measured_in_bytes() -> None:
    from rag_store.sdk import validation

    assert validation.object_key("a" * 255) == "a" * 255
    assert validation.object_key("报" * 85) == "报" * 85      # 255 bytes exactly
    with pytest.raises(validation.ValidationFailure):
        validation.object_key("报" * 86)                      # 258 bytes


def test_a_short_chinese_key_is_still_accepted() -> None:
    """The byte limit must not become an ASCII-only rule by the back door."""
    from rag_store.sdk import validation

    assert validation.object_key("documents/报告 (v2).pdf") == "documents/报告 (v2).pdf"


# --------------------------------------------------------- C3: removed count
def test_deleting_a_missing_key_reports_zero_removed(rest_app) -> None:
    """`removed: 1` for a typo told the caller an object was gone when none was."""
    client, *_ = rest_app

    response = client.delete("/v1/objects/documents/nope.md", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["removed"] == 0
    assert response.json()["keys"] == []


def test_deleting_an_existing_key_reports_one_removed(rest_app) -> None:
    client, _, objects, _ = rest_app
    client.put("/v1/objects/documents/gone.md", headers=AUTH,
               json={"data": base64.b64encode(b"x").decode()})

    response = client.delete("/v1/objects/documents/gone.md", headers=AUTH)

    assert response.json()["removed"] == 1
    assert response.json()["keys"] == ["documents/gone.md"]


# --------------------------------------------- C4: the buckets namespace
def test_deleting_the_buckets_path_is_refused_not_treated_as_a_key(rest_app) -> None:
    """It answered 200 with `removed: 1`, so a caller believed a bucket was gone."""
    client, _, objects, _ = rest_app

    response = client.delete("/v1/objects/buckets/test-documents", headers=AUTH)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert "bucket" in response.json()["message"].lower()
    # Nothing was removed, and the reserved key was never touched.
    assert objects.objects == {}


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE"])
def test_every_object_method_refuses_the_buckets_namespace(rest_app, method) -> None:
    client, *_ = rest_app
    kwargs = {"json": {"data": base64.b64encode(b"x").decode()}} if method == "PUT" else {}

    response = client.request(method, "/v1/objects/buckets/whatever",
                              headers=AUTH, **kwargs)

    # HEAD carries no body by definition, so only its status is assertable.
    assert response.status_code == 400
    if method != "HEAD":
        assert response.json()["error"] == "invalid_request"


# ------------------------------------------- C5: bucket query parameter
def test_ensure_bucket_honours_the_query_parameter(rest_app) -> None:
    """It silently answered for the default bucket instead."""
    client, _, objects, _ = rest_app

    response = client.post("/v1/objects/buckets?bucket=from-query", headers=AUTH, json={})

    assert response.status_code == 200
    assert response.json()["bucket"] == "from-query"


def test_ensure_bucket_rejects_a_query_body_disagreement(rest_app) -> None:
    client, *_ = rest_app

    response = client.post("/v1/objects/buckets?bucket=query-one", headers=AUTH,
                           json={"bucket": "body-one"})

    assert response.status_code == 422
    assert "mismatch" in response.json()["message"]


# ------------------------------------------------------------- C6: /metrics
def test_metrics_endpoint_serves_the_prometheus_text_format(rest_app) -> None:
    """`metrics.CONTENT_TYPE` did not exist, so `/metrics` answered 500."""
    client, *_ = rest_app

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert b"rag_store_" in response.content


def test_metrics_content_type_matches_what_render_emits() -> None:
    """Declaring OpenMetrics while emitting the text format breaks scrapers."""
    from rag_store.sdk import metrics

    assert metrics.CONTENT_TYPE.startswith("text/plain")
    # `generate_latest` has no `# EOF` terminator, which OpenMetrics requires.
    assert not metrics.render().rstrip().endswith(b"# EOF")


# ------------------------------------------------------- audit byte columns
def test_audit_records_the_response_size(rest_app) -> None:
    """`bytes_out` was always 0 because the error paths audited before the
    response existed."""
    client, *_ = rest_app
    client.get("/v1/vector/collections", headers=AUTH)

    entries = client.get("/v1/audit", headers=AUTH,
                         params={"tool": "collections_list"}).json()["entries"]

    assert entries
    assert entries[0]["bytes_out"] > 0


def test_audit_records_the_request_body_size(rest_app) -> None:
    client, *_ = rest_app
    payload = base64.b64encode(b"hello").decode()
    client.put("/v1/objects/documents/sized.md", headers=AUTH,
               json={"data": payload})

    entries = client.get("/v1/audit", headers=AUTH,
                         params={"tool": "object_put"}).json()["entries"]

    assert entries
    assert entries[0]["bytes_in"] > 0



    client, *_ = rest_app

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

    monkeypatch.setattr("rag_store.vector.server.build_server", fake_build_server)
    monkeypatch.setattr("rag_store.object.server.build_server", fake_build_server)

    settings = settings_for(tmp_path, auth_mode="oauth")
    gateway_main.build_app(settings)

    assert captured["verifier"] is not None, "oauth mode must verify bearer tokens"


def test_api_document_lists_every_route() -> None:
    """docs/API.md is the contract an outside team codes against.

    A route added to the code but missing from the doc (or the reverse) is the
    failure this guards: the document names routes as `/v1/...` literals.
    """
    from rag_store.rest import routes

    documented = (Path(__file__).resolve().parents[1] / "docs" / "API.md").read_text()
    import re

    declared = set()
    for route in routes(settings_for(Path("/tmp"))):
        path = getattr(route, "path", "")
        if not path.startswith("/") or path == "/openapi.json":
            continue
        # The catch-all 404 handler has no resource name to document; the
        # document states the rule ("unknown /v1 routes return ErrorBody")
        # rather than listing `/{path}`.
        if path == "/{path:path}":
            continue
        # Starlette spells a catch-all segment `{key:path}`; the document uses
        # the HTTP-facing spelling `{key}`.
        normalised = re.sub(r"\{([^}:]+):path\}", r"{\1}", path)
        declared.add("/v1" + normalised)

    missing = sorted(path for path in declared if path not in documented)
    assert not missing, f"routes missing from docs/API.md: {missing}"


# ----------------------------------------------------------------- graph
def test_graph_health_reports_the_workspace_counts(rest_app) -> None:
    client, _, _, graph = rest_app

    response = client.get("/v1/graph/health", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "connected"
    assert body["workspace"] == "base"


def test_graph_node_round_trip(rest_app) -> None:
    client, _, _, graph = rest_app

    written = client.post("/v1/graph/nodes", headers=AUTH,
                          json={"nodes": [{"entity_id": "阿里巴巴",
                                           "entity_type": "organization"}]})
    assert written.status_code == 200
    assert written.json()["nodes_written"] == 1

    read = client.get("/v1/graph/nodes/阿里巴巴", headers=AUTH)
    assert read.status_code == 200
    assert read.json()["entity_type"] == "organization"


def test_graph_missing_node_is_404(rest_app) -> None:
    client, _, _, _ = rest_app

    response = client.get("/v1/graph/nodes/nope", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_graph_edges_require_write_scope(rest_app, monkeypatch) -> None:
    """A read-only credential must not be able to rewrite the graph."""
    import rag_store.rest as rest

    monkeypatch.setattr(rest, "_caller", lambda request: rest.Caller(
        client_id="reader", subject="reader", scopes=frozenset({"rag:read"})))
    client, _, _, graph = rest_app

    response = client.post("/v1/graph/nodes", headers=AUTH,
                           json={"nodes": [{"entity_id": "x"}]})

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert graph.nodes == {}


def test_graph_subgraph_returns_nodes_and_edges(rest_app) -> None:
    client, _, _, graph = rest_app
    client.post("/v1/graph/nodes", headers=AUTH,
                json={"nodes": [{"entity_id": "a"}, {"entity_id": "b"}]})
    client.post("/v1/graph/edges", headers=AUTH,
                json={"edges": [{"source": "a", "target": "b"}]})

    response = client.get("/v1/graph/nodes/a/subgraph?depth=1", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert {n["entity_id"] for n in body["nodes"]} == {"a", "b"}
    assert len(body["edges"]) == 1


def test_graph_search_requires_a_query(rest_app) -> None:
    client, _, _, _ = rest_app

    response = client.get("/v1/graph/search", headers=AUTH)

    assert response.status_code == 422


def test_graph_search_is_case_insensitive(rest_app) -> None:
    client, _, _, _ = rest_app
    client.post("/v1/graph/nodes", headers=AUTH,
                json={"nodes": [{"entity_id": "Alibaba"}]})

    response = client.get("/v1/graph/search?q=alib", headers=AUTH)

    assert response.status_code == 200
    assert [h["entity_id"] for h in response.json()["hits"]] == ["Alibaba"]


def test_graph_limit_above_the_ceiling_is_refused(rest_app) -> None:
    client, _, _, _ = rest_app

    response = client.get("/v1/graph/nodes?limit=100000", headers=AUTH)

    assert response.status_code == 422


# ------------------------------------------- workbench report: unknown fields
def test_an_unknown_chunk_field_is_refused_not_dropped(rest_app) -> None:
    """The reported bug: `entity_name` came back 200 and stored nothing.

    pydantic's default silently ignores extras, so the caller got a success for
    a write that discarded its field. The body is now refused with the field
    named, which is actionable.
    """
    client, vector, *_ = rest_app
    vector_bytes = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.put("/v1/vector/collections/docs/documents/d1/chunks",
                          headers=AUTH, json={"collection": "docs",
                                              "chunks": ["x"],
                                              "vectors": [vector_bytes],
                                              "entity_name": "杭州"})

    assert response.status_code == 422
    assert "entity_name" in response.json()["message"]
    assert vector.upserts == []


def test_a_collection_create_with_fields_is_refused_not_ignored(rest_app) -> None:
    """`fields` was accepted and the fixed schema silently ignored it."""
    client, *_ = rest_app

    response = client.post("/v1/vector/collections", headers=AUTH,
                           json={"collection": "docs", "dimension": 4,
                                 "fields": [{"name": "entity_name"}]})

    assert response.status_code == 422
    assert "fields" in response.json()["message"]


def test_an_unknown_search_field_is_refused(rest_app) -> None:
    """`output_fields` does not exist; pretending it does is worse than a 422."""
    client, *_ = rest_app
    vector = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.post("/v1/vector/chunks/search", headers=AUTH,
                           json={"collection": "tmp_documents",
                                 "query_vector": vector,
                                 "output_fields": ["entity_name"]})

    assert response.status_code == 422
    assert "output_fields" in response.json()["message"]


# --------------------------------------------------- workbench report: top_k
def test_top_k_above_the_old_ceiling_is_now_accepted(rest_app) -> None:
    """The reported bug: `top_k=51` was a bare 422 with no way to configure it."""
    client, *_ = rest_app
    vector = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.post("/v1/vector/chunks/search", headers=AUTH,
                           json={"collection": "tmp_documents",
                                 "query_vector": vector, "top_k": 51})

    assert response.status_code == 200
    assert response.json()["query"]["top_k"] == 51


def test_top_k_over_the_setting_is_refused_with_the_limit_named(rest_app) -> None:
    """The ceiling is a setting, and the 422 says what it is."""
    import dataclasses

    client, *_ = rest_app
    # `routes()` captures the context at build time; replace it on the app so
    # the request reads a lowered ceiling without rebuilding the app.
    # The TestClient's app is a chain of ASGI wrappers; `state.rest` lives on
    # the innermost Starlette app.
    inner = client.app
    while not hasattr(inner, "state") and hasattr(inner, "app"):
        inner = inner.app
    ctx = inner.state.rest
    inner.state.rest = dataclasses.replace(
        ctx, settings=dataclasses.replace(ctx.settings, max_top_k=60))
    vector = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.post("/v1/vector/chunks/search", headers=AUTH,
                           json={"collection": "tmp_documents",
                                 "query_vector": vector, "top_k": 61})

    assert response.status_code == 422
    assert "60" in response.json()["message"]


# --------------------------------------------- workbench report: radius/search
def test_radius_is_forwarded_to_the_store(rest_app, monkeypatch) -> None:
    """`radius` is LightRAG's similarity floor; dropping it widened results."""
    client, vector_store, *_ = rest_app
    seen = {}
    original = vector_store.search

    def spy(_client, **kwargs):
        seen.update(kwargs)
        return original(_client, **kwargs)

    monkeypatch.setattr(vector_store, "search", spy)
    encoded = base64.b64encode(b"\x00\x00\x80\x3f").decode()

    response = client.post("/v1/vector/chunks/search", headers=AUTH,
                           json={"collection": "tmp_documents",
                                 "query_vector": encoded, "radius": 0.75})

    assert response.status_code == 200
    assert seen["radius"] == 0.75
    assert response.json()["query"]["radius"] == 0.75


# ------------------------------------------ workbench report: REST edge delete
def test_the_rest_surface_can_delete_an_edge(rest_app) -> None:
    """The reported gap: edge delete existed only as an MCP tool."""
    client, _, _, graph = rest_app
    client.post("/v1/graph/nodes", headers=AUTH,
                json={"nodes": [{"entity_id": "a"}, {"entity_id": "b"}]})
    client.post("/v1/graph/edges", headers=AUTH,
                json={"edges": [{"source": "a", "target": "b"}]})

    response = client.request("DELETE", "/v1/graph/edges",
                              headers=AUTH, params={"source": "b", "target": "a"})

    assert response.status_code == 200
    assert response.json()["removed"] == 1
    assert graph.edges == []


def test_deleting_an_edge_requires_the_write_scope(rest_app, monkeypatch) -> None:
    import rag_store.rest as rest

    monkeypatch.setattr(rest, "_caller", lambda request: rest.Caller(
        client_id="reader", subject="reader", scopes=frozenset({"rag:read"})))
    client, _, _, graph = rest_app
    graph.edges.append({"source": "a", "target": "b"})

    response = client.request("DELETE", "/v1/graph/edges", headers=AUTH,
                              params={"source": "a", "target": "b"})

    assert response.status_code == 403
    assert graph.edges


# ------------------------------------------------ workbench report: A1 (HEAD)
def test_head_returns_the_objects_size_not_the_envelope_length(rest_app) -> None:
    """The reported bug: `Content-Length` came from the JSON envelope.

    Starlette adds HEAD to a GET route automatically, and the GET route was
    declared first, so HEAD was answered by `get_object`: it built the full
    inline payload and the framework measured that. The length therefore grew
    with the *key*, not the object.
    """
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/a.md"] = b"abc"

    response = client.head("/v1/objects/documents/probe/a.md", headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-length"] == "3"
    assert response.headers["content-type"].startswith("text/plain")


def test_head_does_not_grow_with_the_key_length(rest_app) -> None:
    """Two 3-byte objects whose keys differ in length must report the same size."""
    client, _vector, objects, _graph = rest_app
    short, long = "a.md", "a" * 20 + ".md"
    objects.objects[f"documents/probe/{short}"] = b"abc"
    objects.objects[f"documents/probe/{long}"] = b"abc"

    first = client.head(f"/v1/objects/documents/probe/{short}", headers=AUTH)
    second = client.head(f"/v1/objects/documents/probe/{long}", headers=AUTH)

    assert first.headers["content-length"] == second.headers["content-length"] == "3"


def test_head_works_above_the_inline_limit(rest_app) -> None:
    """The objects GET cannot return are exactly the ones that need HEAD.

    `stat` reads metadata only, so no inline ceiling applies and the answer is
    a 200 with the real size — not the 413 the GET path produced.
    """
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/big.bin"] = b"x" * 2_000_000

    response = client.head("/v1/objects/documents/probe/big.bin", headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-length"] == "2000000"


def test_head_names_the_object_and_bucket_it_answered_for(rest_app) -> None:
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/a.md"] = b"abc"

    response = client.head("/v1/objects/documents/probe/a.md?bucket=other-bucket",
                           headers=AUTH)

    assert response.headers["x-object-bucket"] == "other-bucket"
    assert response.headers["x-object-key"] == "documents/probe/a.md"


def test_head_of_a_missing_object_is_404(rest_app) -> None:
    client, _vector, objects, _graph = rest_app
    objects.stat_object = lambda key, bucket=None: (_ for _ in ()).throw(
        __import__("rag_store.object.service", fromlist=["ObjectNotFound"])
        .ObjectNotFound(f"object {key} does not exist"))

    response = client.head("/v1/objects/documents/probe/none.md", headers=AUTH)

    assert response.status_code == 404


def test_head_answers_200_with_no_body(rest_app) -> None:
    """A HEAD response must not carry a representation."""
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/a.md"] = b"abc"

    response = client.head("/v1/objects/documents/probe/a.md", headers=AUTH)

    assert response.content == b""
