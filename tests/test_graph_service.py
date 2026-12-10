"""Graph backend: Cypher safety, pagination and the REST contract.

Neo4j is faked at the driver boundary. What these pin is the part a live server
would not catch in review: the workspace label is escaped rather than
interpolated raw, values are always bound parameters, and the list endpoints
paginate instead of returning everything.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from rag_store.graph.service import GraphStore, GraphStoreError, _escape_label
from rag_store.sdk.settings import McpSettings


def settings_for(tmp_path: Path, **overrides) -> McpSettings:
    base = dict(
        gateway_host="127.0.0.1", gateway_port=8765, public_url="",
        auth_mode="dev", dev_token="t", dev_scopes="rag:read,rag:write",
        admin_password="s3cret", access_token_ttl=3600, refresh_token_ttl=3600,
        max_body_bytes=8 * 1024 * 1024, max_inline_object_bytes=1024 * 1024,
        presign_ttl=900, service_version="test", rest_enabled=True,
        mcp_enabled=False,
        audit_database=tmp_path / "audit.sqlite3",
        milvus_uri="", milvus_token="", milvus_database="",
        milvus_collection="c", minio_endpoint="", minio_access_key="",
        minio_secret_key="", minio_bucket="b", minio_secure=False,
        neo4j_uri="bolt://127.0.0.1:7687", neo4j_user="neo4j",
        neo4j_password="pw", neo4j_database="neo4j", neo4j_workspace="",
        neo4j_batch_size=2)
    base.update(overrides)
    return McpSettings(**base)


class FakeSession:
    """Records the Cypher it is given; returns scripted results."""

    def __init__(self, log: list[tuple[str, dict]]):
        self.log = log
        self._rows: list = []
        self._single = None

    def run(self, query: str, **params):
        self.log.append((query, params))
        return self

    def single(self):
        return self._single

    def consume(self):
        return self

    def __iter__(self):
        return iter(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class FakeDriver:
    def __init__(self):
        self.log: list[tuple[str, dict]] = []
        self.session_obj = FakeSession(self.log)

    def session(self, database=None):
        return self.session_obj

    def close(self):
        pass


@pytest.fixture()
def graph(tmp_path):
    driver = FakeDriver()
    store = GraphStore(settings_for(tmp_path), driver=driver)
    return store, driver


# ------------------------------------------------------------- safety
def test_backtick_in_label_is_escaped_not_trusted() -> None:
    assert _escape_label("base") == "base"
    assert _escape_label("x` MATCH (n) DETACH DELETE n //") == \
        "x`` MATCH (n) DETACH DELETE n //"


def test_workspace_label_is_escaped_in_every_query(tmp_path) -> None:
    """A workspace name is configuration, but it still reaches Cypher as a label.

    Labels cannot be parameters, so escaping is the only defence. A name with a
    backtick must appear doubled in the query, never as an opening backtick
    followed by arbitrary text.
    """
    driver = FakeDriver()
    store = GraphStore(settings_for(tmp_path, neo4j_workspace="evil` OR 1=1 //"),
                       driver=driver)
    store.list_nodes(limit=1)
    query, _params = driver.log[-1]
    assert "evil`` OR 1=1 //" in query
    # The whole label is one quoted identifier: open backtick, the name with
    # its inner backtick doubled, close backtick — four backticks in total, and
    # the injected text stays *inside* the identifier.
    assert "`evil`` OR 1=1 //`" in query
    assert query.count("`") == 4


def test_values_are_bound_parameters_not_interpolated(graph) -> None:
    store, driver = graph
    store.get_node("'; MATCH (n) DETACH DELETE n //")
    query, params = driver.log[-1]
    assert "MATCH" in query
    assert params["entity_id"] == "'; MATCH (n) DETACH DELETE n //"
    assert "; MATCH (n) DETACH DELETE n //" not in query


# ---------------------------------------------------------- pagination
def test_list_nodes_asks_for_one_extra_row_to_detect_truncation(graph) -> None:
    store, driver = graph
    driver.session_obj._rows = []
    store.list_nodes(limit=7)
    _query, params = driver.log[-1]
    assert params["limit"] == 8


def test_list_nodes_cursor_uses_an_index_friendly_bound(graph) -> None:
    store, driver = graph
    store.list_nodes(limit=5, cursor="B")
    query, params = driver.log[-1]
    assert "n.entity_id > $after" in query
    assert params["after"] == "B"


def test_edge_cursor_resumes_at_the_pair_not_the_source(graph) -> None:
    """Ordering is on (source, target): resuming at the source alone would
    repeat every edge after the first one of that source."""
    store, driver = graph
    store.list_edges(limit=5, cursor="A\x1fB")
    query, params = driver.log[-1]
    assert "a.entity_id > $after_source" in query
    assert "b.entity_id > $after_target" in query
    assert params["after_source"] == "A"
    assert params["after_target"] == "B"


# --------------------------------------------------------------- write
def test_upsert_nodes_batches_by_configured_size(graph) -> None:
    store, driver = graph
    written = store.upsert_nodes([{"entity_id": f"n{i}"} for i in range(5)])
    assert written == 5
    # batch size 2 over 5 nodes => three UNWIND calls
    assert len(driver.log) == 3
    assert all("UNWIND $rows" in q for q, _ in driver.log)


def test_upsert_nodes_rejects_an_empty_entity_id(graph) -> None:
    store, _ = graph
    with pytest.raises(GraphStoreError, match="entity_id"):
        store.upsert_nodes([{"entity_id": "  "}])


def test_upsert_edges_requires_both_endpoints(graph) -> None:
    store, _ = graph
    with pytest.raises(GraphStoreError, match="source and a target"):
        store.upsert_edges([{"source": "a"}])


def test_upsert_edges_does_not_create_missing_endpoints(graph) -> None:
    """`MATCH` rather than `MERGE` on the endpoints: an edge write must not
    silently create a node, or a typo becomes a permanent phantom entity."""
    store, driver = graph
    store.upsert_edges([{"source": "a", "target": "b"}])
    query, _ = driver.log[-1]
    assert "MATCH (a:" in query and "MATCH (b:" in query
    assert "MERGE (a)-[r:DIRECTED]->(b)" in query


def test_delete_node_detaches_so_no_dangling_edges_remain(graph) -> None:
    store, driver = graph
    store.delete_node("a")
    query, _ = driver.log[-1]
    assert "DETACH DELETE" in query


# -------------------------------------------------------------- health
def test_health_reports_error_without_a_uri(tmp_path) -> None:
    store = GraphStore(settings_for(tmp_path, neo4j_uri=""), driver=FakeDriver())
    payload = store.health()
    assert payload["status"] == "error"
    assert "NEO4J_URI" in payload["error"]


def test_health_reports_connected_with_counts(graph) -> None:
    store, driver = graph

    class _Rec(dict):
        pass

    driver.session_obj._single = _Rec(nodes=4, edges=7)
    payload = store.health()
    assert payload["status"] == "connected"
    assert payload["node_count"] == 4
    assert payload["edge_count"] == 7
