"""Contract tests for the object (MinIO) MCP service, against an in-memory fake."""
from __future__ import annotations

import base64

import pytest
from mcp import Client

from tests.test_mcp_vector import payload, run, settings_for

from rag_store.sdk.audit import AuditLog


class FakeObjectStore:
    endpoints = type("E", (), {
        "minio_endpoint": staticmethod(lambda: "fake:9000"),
        "milvus_uri": staticmethod(lambda: "http://fake:19530"),
        "milvus_database": staticmethod(lambda: ""),
    })()

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def health(self) -> dict:
        return {"status": "connected", "endpoint": "fake:9000",
                "bucket": "test-documents", "buckets": ["test-documents"]}

    def ensure_bucket(self, store=None, bucket=None):
        return object(), False

    def put_object(self, data, key, content_type="application/octet-stream", bucket=None):
        self.objects[key] = data
        return {"bucket": bucket or "test-documents", "key": key,
                "size": len(data), "etag": "etag"}

    def stat_object(self, key, bucket=None) -> dict:
        if key not in self.objects:
            from rag_store.object.service import ObjectStoreError
            raise ObjectStoreError(f"no such object {key}")
        return {"bucket": bucket or "test-documents", "key": key,
                "size": len(self.objects[key]), "etag": "etag",
                "content_type": "text/plain", "last_modified": None}

    def get_object(self, key, bucket=None, max_bytes=None) -> dict:
        from rag_store.object.service import ObjectStoreError
        data = self.objects.get(key)
        if data is None:
            raise ObjectStoreError(f"no such object {key}")
        if max_bytes is not None and len(data) > max_bytes:
            raise ObjectStoreError(
                f"object {key} is {len(data)} bytes, above the {max_bytes}-byte inline limit; "
                "use presign_get for large objects")
        return {"bucket": bucket or "test-documents", "key": key, "size": len(data),
                "content_type": "text/plain", "encoding": "base64",
                "data": base64.b64encode(data).decode(), "truncated": False}

    def list_objects(self, prefix="", bucket=None, limit=1000) -> dict:
        keys = [k for k in sorted(self.objects) if k.startswith(prefix)]
        return {"bucket": bucket or "test-documents", "prefix": prefix,
                "count": len(keys), "truncated": False,
                "objects": [{"key": k, "size": len(self.objects[k]), "etag": "e",
                             "last_modified": None} for k in keys]}

    def remove_object(self, key, bucket=None) -> dict:
        self.objects.pop(key, None)
        return {"bucket": bucket or "test-documents", "removed": 1, "keys": [key]}

    def remove_prefix(self, prefix, bucket=None, limit=1000) -> dict:
        keys = [k for k in self.objects if k.startswith(prefix)][:limit]
        for k in keys:
            self.objects.pop(k)
        return {"bucket": bucket or "test-documents", "removed": len(keys), "keys": keys}

    def presign(self, key, method="GET", bucket=None, expires_in=None) -> dict:
        return {"bucket": bucket or "test-documents", "key": key,
                "url": f"http://fake:9000/{key}?sig=x", "method": method.upper(),
                "expires_in": expires_in or 900}


@pytest.fixture()
def object_server(tmp_path, monkeypatch):
    from rag_store.object import server as object_server_module

    store = FakeObjectStore()
    monkeypatch.setattr(object_server_module, "ObjectStore", lambda *a, **k: store)
    settings = settings_for(tmp_path)
    return object_server_module.build_server(
        settings, AuditLog(settings.audit_database)), store, settings


def test_put_then_get_roundtrip(object_server) -> None:
    server, store, _ = object_server
    body = base64.b64encode(b"hello artifact").decode()

    async def main():
        async with Client(server) as client:
            written = await client.call_tool("object_put", {
                "key": "conversions/c1/doc.md", "data": body,
                "content_type": "text/markdown"})
            read = await client.call_tool("object_get", {"key": "conversions/c1/doc.md"})
            return payload(written), payload(read)

    written, read = run(main())
    assert written["size"] == len(b"hello artifact")
    assert base64.b64decode(read["data"]) == b"hello artifact"
    assert read["encoding"] == "base64"
    assert store.objects["conversions/c1/doc.md"] == b"hello artifact"


def test_inline_get_rejects_oversized_objects(tmp_path, monkeypatch) -> None:
    from rag_store.object import server as object_server_module

    store = FakeObjectStore()
    store.objects["documents/big/original.pdf"] = b"x" * 4096
    monkeypatch.setattr(object_server_module, "ObjectStore", lambda *a, **k: store)
    settings = settings_for(tmp_path, max_inline_object_bytes=1024)
    server = object_server_module.build_server(settings, AuditLog(settings.audit_database))

    async def main():
        async with Client(server) as client:
            return await client.call_tool("object_get", {"key": "documents/big/original.pdf"})

    result = run(main())
    assert result.is_error is True
    assert "presign_get" in result.content[0].text


def test_remove_prefix_cleans_a_conversion(object_server) -> None:
    server, store, _ = object_server
    store.objects = {"conversions/c1/a.md": b"1", "conversions/c1/b.json": b"2",
                     "conversions/c2/c.md": b"3"}

    async def main():
        async with Client(server) as client:
            return await client.call_tool("object_remove_prefix",
                                          {"prefix": "conversions/c1/"})

    data = payload(run(main()))
    assert data["removed"] == 2
    assert set(store.objects) == {"conversions/c2/c.md"}


def test_presign_returns_url_and_ttl(object_server) -> None:
    server, _, _ = object_server

    async def main():
        async with Client(server) as client:
            return await client.call_tool("presign_put", {
                "key": "documents/d1/original.pdf", "expires_in": 300})

    data = payload(run(main()))
    assert data["method"] == "PUT"
    assert data["expires_in"] == 300
    assert data["url"].startswith("http://fake:9000/")


@pytest.mark.parametrize("key", ["../escape", "a/../../b", ""])
def test_path_traversal_is_rejected(object_server, key) -> None:
    server, _, _ = object_server

    async def main():
        async with Client(server) as client:
            return await client.call_tool("object_put", {
                "key": key, "data": base64.b64encode(b"x").decode()})

    result = run(main())
    assert result.is_error is True


def test_object_list_is_prefix_scoped(object_server) -> None:
    server, store, _ = object_server
    store.objects = {"conversions/c1/a.md": b"1", "documents/d1/x.pdf": b"2"}

    async def main():
        async with Client(server) as client:
            return await client.call_tool("object_list", {"prefix": "conversions/"})

    data = payload(run(main()))
    assert [o["key"] for o in data["objects"]] == ["conversions/c1/a.md"]
