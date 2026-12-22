"""`/v1/graph`: nodes, edges, neighbours, subgraph, search.

The gateway and its three stores are faked in `conftest.py`; what these pin is
the HTTP behaviour, not Milvus or MinIO.
"""
from __future__ import annotations

import base64
import time

import pytest

from tests.conftest import AUTH, rest_app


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



