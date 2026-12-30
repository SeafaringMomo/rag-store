"""Shared fixtures for the `/v1` REST tests.

The stores are faked here and nowhere else: every `test_rest_*` file takes
`rest_app` from this conftest, so one change to the fake cannot leave one file
testing a different gateway than another.

Split from a single `test_mcp_rest.py`: that file reached 1200 lines covering
auth, vector, object, graph, audit and metrics, and a change to one of them
meant reading past the other five.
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

    def list_collections(self, _client, database=None) -> dict:
        return {"names": ["tmp_documents"], "database": database or "default"}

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

    def presign(self, key, method="GET", bucket=None, expires_in=None) -> dict:
        # The real shape: the URL is a *top-level* field, which is what the
        # presentation rule has to match.
        return {"bucket": bucket or "test-documents", "key": key,
                "url": f"http://minio.test/{bucket}/{key}?sig=x",
                "method": method.upper(), "expires_in": expires_in or 900}

    def ensure_bucket(self, bucket=None) -> tuple[dict, bool]:
        """Returns (bucket info, created) — the store's own contract."""
        name = bucket or "test-documents"
        created = name not in self.buckets
        self.buckets.add(name)
        return {"bucket": name, "created": created}, created


class FakeGraphStore:
    """Stands in for Neo4j: the REST layer is what these tests pin.

    `workspace` is modelled as a label on each node rather than a separate
    store per label, because the REST tests that matter are about the parameter
    reaching the store and the response naming the label it answered for.
    """

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.edges: list[dict] = []
        # Which workspace the last call asked for, so a test can assert the
        # request parameter reached the store instead of the configured default.
        self.last_workspace: str | None = None

    def label_for(self, workspace=None) -> str:
        return workspace or "base"

    def health(self, *, database=None, workspace=None) -> dict:
        self.last_workspace = self.label_for(workspace)
        return {"status": "connected", "uri": "bolt://fake:7687", "database": "neo4j",
                "workspace": self.label_for(workspace), "node_count": len(self.nodes),
                "edge_count": len(self.edges), "workspaces": ["base"], "error": None}

    def get_node(self, entity_id, *, database=None, workspace=None):
        return self.nodes.get(entity_id)

    def list_nodes(self, entity_type="", limit=100, cursor="", database=None,
                   workspace=None, order="entity_id"):
        items = sorted(self.nodes.values(), key=lambda n: n["entity_id"])
        if entity_type:
            items = [n for n in items if n.get("entity_type") == entity_type]
        if order == "degree":
            degree = {}
            for edge in self.edges:
                for end in (edge["source"], edge["target"]):
                    degree[end] = degree.get(end, 0) + 1
            items = sorted(items, key=lambda n: (-degree.get(n["entity_id"], 0),
                                                 n["entity_id"]))
        elif cursor:
            items = [n for n in items if n["entity_id"] > cursor]
        page = items[:limit]
        return {"workspace": self.label_for(workspace), "count": len(page),
                "truncated": len(items) > limit,
                "next_cursor": None if order == "degree" else None,
                "nodes": page}

    def list_edges(self, limit=100, cursor="", database=None, workspace=None):
        page = self.edges[:limit]
        return {"workspace": self.label_for(workspace), "count": len(page),
                "truncated": len(self.edges) > limit, "next_cursor": None,
                "edges": page}

    def neighbors(self, entity_id, *, limit=100, database=None, workspace=None):
        out = [{"neighbor": e["target"] if e["source"] == entity_id else e["source"],
                "direction": "out" if e["source"] == entity_id else "in",
                "edge": e}
               for e in self.edges if entity_id in (e["source"], e["target"])][:limit]
        return {"workspace": self.label_for(workspace), "entity_id": entity_id,
                "count": len(out), "truncated": False, "neighbors": out}

    def subgraph(self, entity_id, *, depth=1, limit=200, database=None,
                 workspace=None):
        neighbor_ids = {e["target"] if e["source"] == entity_id else e["source"]
                        for e in self.edges if entity_id in (e["source"], e["target"])}
        nodes = [self.nodes[i] for i in ({entity_id} | neighbor_ids) if i in self.nodes]
        edges = [e for e in self.edges
                 if e["source"] in {n["entity_id"] for n in nodes}
                 and e["target"] in {n["entity_id"] for n in nodes}]
        return {"workspace": self.label_for(workspace), "entity_id": entity_id,
                "depth": depth, "nodes": nodes, "edges": edges, "truncated": False}

    def search(self, query, *, limit=20, database=None, workspace=None):
        hits = [{"entity_id": n["entity_id"], "score": 1.0,
                 "entity_type": n.get("entity_type", ""),
                 "description": n.get("description", "")}
                for n in self.nodes.values()
                if query.lower() in n["entity_id"].lower()][:limit]
        return {"workspace": self.label_for(workspace), "query": query,
                "total": len(hits), "truncated": False, "hits": hits}

    def upsert_nodes(self, nodes, *, database=None, workspace=None):
        for node in nodes:
            existing = self.nodes.get(node["entity_id"], {})
            merged = {**existing, **node}
            merged.setdefault("extra", {})
            self.nodes[node["entity_id"]] = merged
        return len(nodes)

    def upsert_edges(self, edges, *, database=None, workspace=None):
        self.edges.extend(edges)
        return len(edges)

    def delete_node(self, entity_id, *, database=None, workspace=None):
        existed = self.nodes.pop(entity_id, None) is not None
        self.edges = [e for e in self.edges
                      if entity_id not in (e["source"], e["target"])]
        return 1 if existed else 0

    def delete_edge(self, source, target, *, database=None, workspace=None):
        # Undirected, like the real store: the pair is one relationship from
        # either end.
        pair = {source, target}
        before = len(self.edges)
        self.edges = [e for e in self.edges
                      if {e["source"], e["target"]} != pair]
        return before - len(self.edges)

    def delete_by_source(self, source_id, *, database=None, workspace=None):
        # Nodes are dropped for the matching source_id only, and their edges go
        # with them — the real store does both in one statement.
        doomed = {n["entity_id"] for n in self.nodes.values()
                  if n.get("source_id") == source_id}
        edges_before = len(self.edges)
        self.edges = [e for e in self.edges
                      if e["source"] not in doomed and e["target"] not in doomed]
        for entity_id in doomed:
            del self.nodes[entity_id]
        return {"workspace": self.label_for(workspace), "source_id": source_id,
                "nodes_deleted": len(doomed),
                "edges_deleted": edges_before - len(self.edges)}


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
