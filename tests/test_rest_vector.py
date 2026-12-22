"""`/v1/vector`: collection create/drop, chunk write, search, read back.

The gateway and its three stores are faked in `conftest.py`; what these pin is
the HTTP behaviour, not Milvus or MinIO.
"""
from __future__ import annotations

import base64
import time

import pytest

from tests.conftest import AUTH, rest_app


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



