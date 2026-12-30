"""The audit trail and the `/metrics` endpoint.

The gateway and its three stores are faked in `conftest.py`; what these pin is
the HTTP behaviour, not Milvus or MinIO.
"""
from __future__ import annotations

import base64
import time

import pytest

from tests.conftest import AUTH, rest_app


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
