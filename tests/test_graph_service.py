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
from rag_store.sdk.settings import Settings


def settings_for(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        gateway_host="127.0.0.1", gateway_port=8765, public_url="",
        auth_mode="dev", dev_token="t", dev_scopes="rag:read,rag:write",
        admin_password="s3cret", access_token_ttl=3600, refresh_token_ttl=3600,
        max_body_bytes=8 * 1024 * 1024, max_inline_object_bytes=1024 * 1024,
        presign_ttl=900, service_version="test", rest_enabled=True,
        mcp_enabled=False,
        audit_database=tmp_path / "audit.sqlite3",
        # Pinned empty: `Settings` reads `.env` at import, so a checkout
        # configured for PostgreSQL would otherwise point the test suite at
        # the deployment's own database.
        database_url="", database_schema="ragstore",
        milvus_uri="", milvus_token="", milvus_database="",
        milvus_collection="c", minio_endpoint="", minio_access_key="",
        minio_secret_key="", minio_bucket="b", minio_secure=False,
        neo4j_uri="bolt://127.0.0.1:7687", neo4j_user="neo4j",
        neo4j_password="pw", neo4j_database="neo4j", neo4j_workspace="",
        neo4j_batch_size=2)
    base.update(overrides)
    return Settings(**base)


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


class _Rel:
    """A relationship as `list_edges` reads it: dict-able, with start/end nodes."""

    def __init__(self, start: dict, end: dict, props: dict):
        self._props = props
        self.start_node = start
        self.end_node = end

    def __iter__(self):
        return iter(self._props.items())

    def keys(self):
        return self._props.keys()

    def __getitem__(self, key):
        return self._props[key]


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
    """Ordering is on the canonical `(lo, hi)` pair: resuming at the source
    alone would repeat every edge after the first one of that source."""
    store, driver = graph
    store.list_edges(limit=5, cursor="A\x1fB")
    query, params = driver.log[-1]
    assert "lo.entity_id > $after_source" in query
    assert "hi.entity_id > $after_target" in query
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
    assert "MERGE (a)-[r:DIRECTED]-" in query


def test_upsert_edges_is_undirected_and_idempotent(graph) -> None:
    """LightRAG's contract is undirected: A->B and B->A are one relationship.

    The merge sorts the pair (`lo`/`hi`) and merges an undirected pattern, so
    whichever end a writer names matches the same relationship. The writer's
    direction survives on the relationship as `source`/`target`.
    """
    store, driver = graph
    store.upsert_edges([{"source": "b", "target": "a"}])
    query, _ = driver.log[-1]
    assert "MERGE (a)-[r:DIRECTED]-(b)" in query, query
    assert "MERGE (a)-[r:DIRECTED]->(b)" not in query, query
    assert "THEN row.src ELSE row.tgt" in query  # canonical ordering
    assert "r.source = row.src" in query and "r.target = row.tgt" in query


def test_delete_node_detaches_so_no_dangling_edges_remain(graph) -> None:
    store, driver = graph
    store.delete_node("a")
    query, _ = driver.log[-1]
    assert "DETACH DELETE" in query


# ------------------------------------------------- delete by source
def test_delete_by_source_matches_the_property_and_scopes_the_label(graph) -> None:
    """One statement removes the nodes and their incident edges.

    The property is bound, never interpolated, and both the node and the far
    end of the edge stay inside the workspace label — a source id from another
    workspace must not be reachable through a shared edge.
    """
    store, driver = graph
    store.delete_by_source("doc1")
    query, params = driver.log[-1]
    assert "n.source_id = $source_id" in query, query
    assert params["source_id"] == "doc1"
    assert query.count(":`base`") == 2, query      # nodes and edge far end
    assert "DETACH DELETE" in query
    # `count(r)` after the delete would count survivors; the sizes come from
    # the collected lists.
    assert "size(doomed)" in query and "size(rels)" in query, query


def test_delete_by_source_reports_the_counts(graph) -> None:
    store, driver = graph

    class _Rec(dict):
        pass

    driver.session_obj._single = _Rec(nodes=3, edges=2)
    payload = store.delete_by_source("doc1")
    assert payload == {"workspace": "base", "source_id": "doc1",
                       "nodes_deleted": 3, "edges_deleted": 2}


def test_delete_by_source_refuses_an_empty_id(graph) -> None:
    store, driver = graph
    with pytest.raises(GraphStoreError):
        store.delete_by_source("   ")
    assert driver.log == []


def test_delete_by_source_uses_the_requested_workspace_label(graph) -> None:
    store, driver = graph
    store.delete_by_source("doc1", workspace="lightrag")
    query, _ = driver.log[-1]
    assert ":`lightrag`" in query
    assert ":`base`" not in query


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


# ------------------------------------------------- workbench report: undirected
def test_reads_use_the_undirected_pattern(graph) -> None:
    """Edges are stored undirected (LightRAG's contract), so every read must
    match them from either end. `a <> b` stops the undirected pattern from
    returning the same relationship twice."""
    store, driver = graph
    for call in (lambda: store.list_edges(), lambda: store.neighbors("a"),
                 lambda: store.delete_edge("a", "b")):
        start = len(driver.log)
        call()
        (query, _params), = driver.log[start:]
        assert "-[r:DIRECTED]-" in query, query
        assert "-[r:DIRECTED]->" not in query, query

    store.list_edges()
    start = len(driver.log) - 1
    (list_query, _params), = driver.log[start:]
    assert "a <> b" in list_query, list_query


def test_unknown_edge_properties_survive_in_extra() -> None:
    """Reported bug: `confidence` was dropped because pydantic ignored extras.

    The module's contract says unknown properties round-trip through `extra`;
    the contract models fold them in rather than discarding them.
    """
    from rag_store.graph.contracts import EdgeUpsert, NodeUpsert

    edge = EdgeUpsert.model_validate({"source": "a", "target": "b",
                                      "confidence": 0.9})
    node = NodeUpsert.model_validate({"entity_id": "a", "confidence": 0.8,
                                      "extra": {"kept": 1}})

    assert edge.extra == {"confidence": 0.9}
    assert node.extra == {"kept": 1, "confidence": 0.8}


def test_list_edges_collapses_the_undirected_mirror_row(graph) -> None:
    """An undirected match yields one row per orientation; the query folds to
    the canonical pair and `WITH DISTINCT r` so an edge is listed once."""
    store, driver = graph
    store.list_edges()
    query, _ = driver.log[-1]
    assert "WITH DISTINCT r" in query
    assert "lo.entity_id" in query and "hi.entity_id" in query


def test_edge_direction_props_do_not_leak_into_extra(graph) -> None:
    """`source`/`target` are reported as direction, not as caller properties."""
    store, driver = graph
    driver.session_obj._rows = [{
        "source": "a", "target": "b", "lo": "a", "hi": "b",
        "r": _Rel({"entity_id": "a"}, {"entity_id": "b"},
                  {"source": "a", "target": "b", "weight": 1.0})}]

    payload = store.list_edges()
    edge = payload["edges"][0]

    assert edge["source"] == "a" and edge["target"] == "b"
    assert edge["extra"] == {}


# ------------------------------------------------- workbench report: A2
def _search_rows(driver, rows):
    driver.session_obj._rows = rows


def test_search_returns_hits_and_reports_whether_it_truncated(graph) -> None:
    """`total` used to be `limit + 1` for any truncated result — the extra row
    the query asks for to *detect* truncation was being reported as a match, so
    `total` never equalled `len(hits)`."""
    store, driver = graph
    _search_rows(driver, [
        {"entity_id": "ProbeA", "entity_type": "t", "description": "d"},
        {"entity_id": "ProbeB", "entity_type": "t", "description": "d"},
        {"entity_id": "ProbeC", "entity_type": "t", "description": "d"},
    ])

    payload = store.search("Probe", limit=2)

    assert payload["total"] == 2 == len(payload["hits"])
    assert payload["truncated"] is True
    assert [hit["entity_id"] for hit in payload["hits"]] == ["ProbeA", "ProbeB"]


def test_search_score_is_a_rank_not_a_similarity(graph) -> None:
    """`1.0` means the query is in `entity_id`; `0.5` means only the description."""
    store, driver = graph
    _search_rows(driver, [
        {"entity_id": "Probe", "entity_type": "", "description": "d"},
        {"entity_id": "Other", "entity_type": "", "description": "mentions probe"},
    ])

    payload = store.search("probe", limit=10)

    assert {hit["entity_id"]: hit["score"] for hit in payload["hits"]} == {
        "Probe": 1.0, "Other": 0.5}


def test_search_results_are_ordered_so_a_repeat_call_is_stable(graph) -> None:
    store, driver = graph

    store.search("Probe", limit=2)

    query, _params = driver.log[-1]
    assert "ORDER BY entity_id" in query, query


# -------------------------------- workbench feedback, 2026-12-25 round
def test_a_request_workspace_is_escaped_like_the_configured_one(tmp_path) -> None:
    """`?workspace=` reaches Cypher as a label, so it gets the same escaping.

    It is caller-supplied now, which makes the escaping a security boundary
    rather than a hygiene rule about configuration.
    """
    driver = FakeDriver()
    store = GraphStore(settings_for(tmp_path), driver=driver)

    store.list_nodes(limit=1, workspace="evil` OR 1=1 //")

    query, _params = driver.log[-1]
    assert "`evil`` OR 1=1 //`" in query
    assert query.count("`") == 4


def test_an_absent_workspace_falls_back_to_the_configured_one(graph) -> None:
    store, driver = graph

    store.list_nodes(limit=1)

    query, _params = driver.log[-1]
    assert "`base`" in query


def test_health_counts_edges_inside_the_label() -> None:
    """The edge match carries the label on both ends.

    Without it the count was the database's `:DIRECTED` total while the node
    count was the workspace's, so the two numbers described different graphs.
    """
    driver = FakeDriver()
    store = GraphStore(settings_for(Path("/tmp")), driver=driver)

    class _Rec(dict):
        pass

    driver.session_obj._single = _Rec(nodes=2, edges=1)
    store.health()

    query = next(q for q, _ in driver.log if "count(n) AS nodes" in q)
    assert "OPTIONAL MATCH (a:`base`)-[r:DIRECTED]-(b:`base`)" in query
    assert "WHERE a <> b" in query


def test_neighbors_does_not_walk_into_another_label(graph) -> None:
    """The far end of a traversal is labelled, so a hop stays in the workspace."""
    store, driver = graph

    store.neighbors("a")

    query, _params = driver.log[-1]
    assert "-(m:`base`)" in query


def test_degree_order_counts_within_the_workspace(graph) -> None:
    store, driver = graph

    store.list_nodes(order="degree", limit=3)

    query, _params = driver.log[-1]
    assert "count(DISTINCT r) AS degree" in query
    assert "ORDER BY degree DESC, n.entity_id ASC" in query
    # The degree match is scoped on both ends.
    assert "(n)-[r:DIRECTED]-(m:`base`)" in query


def test_degree_order_reports_no_cursor(graph) -> None:
    """A cursor over a different order would silently skip rows."""
    store, driver = graph
    driver.session_obj._rows = [{"n": _Node({"entity_id": f"n{i}"})} for i in range(4)]

    payload = store.list_nodes(order="degree", limit=2)

    assert payload["truncated"] is True
    assert payload["next_cursor"] is None


class _Node:
    """Minimal node for `_node_payload`: a label set and a property map."""

    def __init__(self, props: dict):
        self._props = props
        self.labels = {"base"}

    def __iter__(self):
        return iter(self._props.items())

    def keys(self):
        return self._props.keys()

    def __getitem__(self, key):
        return self._props[key]
