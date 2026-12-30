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





# ----------------------------------------- workbench feedback, 2026-12-25 round
def test_health_counts_edges_inside_the_workspace(rest_app, monkeypatch) -> None:
    """`edge_count` counted the whole database while `node_count` was scoped.

    The health query matched `()-[r:DIRECTED]-()` with no label on either end,
    so a workspace holding one edge reported 293 when the database held that
    many in total. Both numbers now describe the same label.
    """
    client, _, _, graph = rest_app
    graph.nodes["a"] = {"entity_id": "a", "extra": {}}
    graph.nodes["b"] = {"entity_id": "b", "extra": {}}
    graph.edges.append({"source": "a", "target": "b"})

    body = client.get("/v1/graph/health", headers=AUTH).json()

    assert body["node_count"] == 2
    assert body["edge_count"] == 1
    # The labels present in the database, so a client can spot a workspace
    # mismatch instead of seeing an empty graph and no explanation.
    assert "workspaces" in body


def test_an_entity_id_with_a_slash_is_reachable_by_query_parameter(rest_app) -> None:
    """LightRAG ids may contain `/`; a path segment cannot carry one.

    Percent-encoding the slash does not help: the framework decodes it before
    routing, so the id becomes extra path segments and matches nothing.
    `?entity_id=` passes it through untouched.
    """
    client, _, _, _ = rest_app
    client.post("/v1/graph/nodes", headers=AUTH,
                json={"nodes": [{"entity_id": "Docs/Features.Md"}]})

    fetched = client.get("/v1/graph/node", headers=AUTH,
                         params={"entity_id": "Docs/Features.Md"})
    neighbours = client.get("/v1/graph/node/neighbors", headers=AUTH,
                            params={"entity_id": "Docs/Features.Md"})

    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["entity_id"] == "Docs/Features.Md"
    assert neighbours.status_code == 200


def test_an_entity_query_without_an_id_is_400(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/graph/node", headers=AUTH)

    assert response.status_code == 400
    assert "entity_id" in response.json()["message"]


def test_nodes_can_be_ordered_by_degree(rest_app) -> None:
    """The graph page's first screen is "which entities appear most"."""
    client, _, _, _ = rest_app
    client.post("/v1/graph/nodes", headers=AUTH,
                json={"nodes": [{"entity_id": "hub"}, {"entity_id": "leaf"},
                                {"entity_id": "spoke"}]})
    client.post("/v1/graph/edges", headers=AUTH,
                json={"edges": [{"source": "hub", "target": "leaf"},
                                {"source": "hub", "target": "spoke"}]})

    body = client.get("/v1/graph/nodes?order=degree", headers=AUTH).json()

    assert body["nodes"][0]["entity_id"] == "hub"
    assert body["next_cursor"] is None


def test_an_unknown_order_is_refused_not_ignored(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/graph/nodes?order=alphabetical", headers=AUTH)

    assert response.status_code == 422
    assert "order" in response.json()["message"]


def test_an_unknown_query_parameter_is_refused(rest_app) -> None:
    """The write side rejects unknown body fields; the read side now does too.

    A silently ignored `order=degree` returned results the caller believed were
    sorted, which is the same failure as a stored-away `entity_name`: a 200 for
    something that did not happen.
    """
    client, *_ = rest_app

    response = client.get("/v1/graph/nodes?nonsense=1", headers=AUTH)

    assert response.status_code == 422
    assert "nonsense" in response.json()["message"]


def test_the_workspace_parameter_reaches_the_store(rest_app) -> None:
    """`?workspace=` picks the label; the response names the one that answered.

    A response that always said `base` left the caller unable to tell "the graph
    is empty" from "the graph you wrote is not the one I am reading".
    """
    client, *_ = rest_app

    response = client.get("/v1/graph/nodes?workspace=lightrag", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["workspace"] == "lightrag"


# ------------------------------------------------- delete by source
def _seed_two_sources(client) -> None:
    """Two documents' worth of entities, sharing one edge."""
    client.post("/v1/graph/nodes", headers=AUTH, json={"nodes": [
        {"entity_id": "A", "source_id": "doc1"},
        {"entity_id": "B", "source_id": "doc1"},
        {"entity_id": "C", "source_id": "doc2"}]})
    client.post("/v1/graph/edges", headers=AUTH, json={"edges": [
        {"source": "A", "target": "B", "source_id": "doc1"},
        {"source": "B", "target": "C", "source_id": "doc1"}]})


def test_delete_by_source_removes_its_nodes_and_their_edges(rest_app) -> None:
    """Deleting a document must not leave its entities behind.

    This is the gap workbench reported (B1): with only `delete_node`, a client
    does not know which ids a document produced, and paging the graph to find
    out can stop early while reporting success.
    """
    client, _, _, graph = rest_app
    _seed_two_sources(client)

    response = client.delete("/v1/graph/source/doc1", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {"workspace": "base", "source_id": "doc1",
                               "nodes_deleted": 2, "edges_deleted": 2}
    assert set(graph.nodes) == {"C"}
    assert graph.edges == []


def test_delete_by_source_leaves_other_sources_alone(rest_app) -> None:
    client, _, _, graph = rest_app
    _seed_two_sources(client)

    client.delete("/v1/graph/source/doc1", headers=AUTH)

    assert "C" in graph.nodes
    assert graph.nodes["C"]["source_id"] == "doc2"


def test_delete_by_source_is_a_no_op_for_an_unknown_source(rest_app) -> None:
    """Nothing to delete is a 200 with zeros, not a 404.

    The document may never have produced entities, or may have been deleted
    already; both make the caller's retry safe.
    """
    client, _, _, graph = rest_app
    _seed_two_sources(client)

    response = client.delete("/v1/graph/source/doc-never-indexed", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["nodes_deleted"] == 0
    assert response.json()["edges_deleted"] == 0
    assert len(graph.nodes) == 3


def test_delete_by_source_needs_write_scope(rest_app, monkeypatch) -> None:
    client, _, _, graph = rest_app
    _seed_two_sources(client)

    import rag_store.rest as rest

    monkeypatch.setattr(rest, "_caller", lambda request: rest.Caller(
        client_id="reader", subject="reader", scopes=frozenset({"rag:read"})))
    response = client.delete("/v1/graph/source/doc1", headers=AUTH)

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert len(graph.nodes) == 3


def test_delete_by_source_refuses_an_unknown_query_parameter(rest_app) -> None:
    client, *_ = rest_app

    response = client.delete("/v1/graph/source/doc1?source_id=doc1", headers=AUTH)

    assert response.status_code == 422
    assert "source_id" in response.json()["message"]


def test_delete_by_source_carries_the_workspace(rest_app) -> None:
    client, _, _, graph = rest_app
    _seed_two_sources(client)

    response = client.delete("/v1/graph/source/doc1?workspace=lightrag", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["workspace"] == "lightrag"
