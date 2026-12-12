"""Shared fakes for the TUI tests.

The TUI is a REST client, so a fake gateway is just a routed
`httpx.MockTransport`. That keeps every test off a live Milvus/MinIO/Neo4j
while still exercising the real request/response path.
"""
from __future__ import annotations

import json
from typing import Any, Callable

import httpx

HEALTH_OK: dict[str, Any] = {
    "status": "connected", "gateway": "rag-store", "version": "0.2.0",
    "auth_mode": "dev", "rest_base": "http://127.0.0.1:8765/v1",
    "vector": {"status": "connected", "uri": "http://milvus:19530",
               "database": "default", "collections": ["docs"]},
    "object": {"status": "connected", "endpoint": "minio:9000",
               "bucket": "documents", "bucket_ready": True,
               "buckets": ["documents"], "error": None},
    "graph": {"status": "connected", "uri": "bolt://neo4j:7687",
              "database": "neo4j", "workspace": "base",
              "node_count": 3, "edge_count": 2, "error": None},
}

HEALTHZ_OK: dict[str, Any] = {
    "status": "ok", "service": "rag-store", "version": "0.2.0",
    "auth_mode": "dev",
    "protocols": {"rest": "http://127.0.0.1:8765/v1", "mcp": None},
    "issuer": "http://127.0.0.1:8765",
}


def error_body(error: str, message: str, detail: Any = None) -> dict[str, Any]:
    return {"error": error, "message": message, "detail": detail}


class FakeGateway:
    """Routes (method, path-without-query-prefix) to a (status, body) response.

    `routes` keys are relative to `/v1`, e.g. `"GET /health"`.
    """

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, Any]] = {
            "GET /health": (200, HEALTH_OK),
        }
        self.calls: list[tuple[str, str, Any]] = []
        self.healthz: tuple[int, Any] = (200, HEALTHZ_OK)

    def route(self, key: str, status: int, body: Any) -> None:
        self.routes[key] = (status, body)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        self.calls.append((method, path, request.content or None))

        if path == "/healthz":
            status, body = self.healthz
            return httpx.Response(status, json=body)

        if not path.startswith("/v1"):
            return httpx.Response(404, json=error_body("not_found", "no route"))
        relative = path[len("/v1"):] or "/"
        key = f"{method} {relative}"
        if key not in self.routes:
            return httpx.Response(404, json=error_body(
                "not_found", f"no such route: {method} {path}"))
        status, body = self.routes[key]
        return httpx.Response(status, json=body)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def make_client(fake: FakeGateway):
    from rag_store.tui.client import Connection, StoreClient

    return StoreClient(Connection(url="http://127.0.0.1:8765", token="t0ken"),
                       transport=fake.transport)
