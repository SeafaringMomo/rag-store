"""Vector backend: the read-back shape and the destructive calls.

Milvus is faked at the client boundary. What these pin is what a live server
cannot show in a review: `chunks_list` must return the same metadata shape
`search` does, and dropping a collection must be an explicit, separate call.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from rag_store.sdk.settings import Settings
from rag_store.vector.service import (CollectionNotFound, VectorStore,
                                      VectorStoreError)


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
        milvus_uri="http://127.0.0.1:19530", milvus_token="", milvus_database="",
        milvus_collection="c", minio_endpoint="", minio_access_key="",
        minio_secret_key="", minio_bucket="b", minio_secure=False,
        neo4j_uri="", neo4j_user="", neo4j_password="", neo4j_database="",
        neo4j_workspace="")
    base.update(overrides)
    return Settings(**base)


class FakeMilvus:
    """Only what the SQL-free paths touch: field discovery and `query`."""

    def __init__(self, rows: list[dict], fields: list[str] | None = None,
                 exists: bool = True) -> None:
        self.rows = rows
        self._fields = fields or ["id", "doc_id", "doc_name", "chunk_index",
                                  "content", "title", "url", "page", "metadata"]
        self.exists = exists
        self.dropped: list[str] = []
        self.filter = ""

    def has_collection(self, _name: str) -> bool:
        return self.exists

    def list_collections(self) -> list[str]:
        return []

    def describe_collection(self, _name: str) -> dict:
        return {"fields": [{"name": n} for n in self._fields]}

    def query(self, *, collection_name, filter, output_fields, limit, **kwargs):
        self.filter = filter
        # Milvus returns *only* the requested fields. Projecting here is what
        # makes this fake able to catch a missing entry in output_fields —
        # returning the whole row hid exactly the bug this file pins.
        return [{name: row.get(name) for name in output_fields} for row in self.rows]

    def drop_collection(self, *, collection_name: str) -> None:
        self.dropped.append(collection_name)


def test_document_chunks_returns_the_same_metadata_shape_as_search(tmp_path) -> None:
    """B6: a chunks_list round trip used to blank out doc_name and collection.

    `doc_name` is its own Milvus column, not a key inside the metadata JSON, so
    reading it back out of `metadata` always produced `""`. `collection` is the
    call's argument and is never stored at all. Both must be filled in, or a
    caller that rebuilds an index from chunks_list silently loses the title.
    """
    store = VectorStore(settings_for(tmp_path))
    client = FakeMilvus([{
        "id": "doc1-0", "doc_id": "doc1", "doc_name": "报告.pdf", "chunk_index": 0,
        "content": "hello", "title": "报告.pdf", "url": None, "page": 3,
        "metadata": {"section": "2.1", "chunk_index": 0, "embedding_model": "bge-m3"},
    }])

    chunk = store.document_chunks(client, "docs", "doc1")[0]

    assert chunk["metadata"]["doc_name"] == "报告.pdf"
    assert chunk["metadata"]["collection"] == "docs"
    assert chunk["metadata"]["section"] == "2.1"
    assert chunk["metadata"]["embedding_model"] == "bge-m3"
    assert chunk["page"] == 3
    assert chunk["title"] == "报告.pdf"


def test_document_chunks_tolerates_a_null_metadata_column(tmp_path) -> None:
    """An old row may have no metadata at all; the shape must still hold."""
    store = VectorStore(settings_for(tmp_path))
    client = FakeMilvus([{"id": "d-0", "doc_id": "d", "chunk_index": 0,
                          "content": "x", "metadata": None}])

    chunk = store.document_chunks(client, "docs", "d")[0]

    assert chunk["metadata"]["collection"] == "docs"
    assert chunk["metadata"]["section"] is None


def test_drop_collection_deletes_it(tmp_path) -> None:
    """B7: cleanup through the gateway, not a side door into pymilvus."""
    store = VectorStore(settings_for(tmp_path))
    client = FakeMilvus([])

    result = store.drop_collection(client, "probe_123")

    assert result == {"collection": "probe_123", "dropped": True}
    assert client.dropped == ["probe_123"]


def test_drop_collection_refuses_a_missing_collection(tmp_path) -> None:
    """A typo must be an error, not a silent success."""
    store = VectorStore(settings_for(tmp_path))
    client = FakeMilvus([], exists=False)

    with pytest.raises(CollectionNotFound, match="does not exist"):
        store.drop_collection(client, "typo")

    assert client.dropped == []


class _SearchingMilvus(FakeMilvus):
    """Records the `search_params` the store sends."""

    def __init__(self) -> None:
        super().__init__([])
        self.search_params: dict = {}

    def search(self, *, collection_name, data, limit, output_fields, filter,
               search_params, consistency_level):
        self.search_params = search_params
        return [[]]


def test_radius_is_sent_as_milvus_radius_not_range_filter(tmp_path) -> None:
    """Milvus asserts `range_filter > radius`.

    For COSINE the reported value is similarity, so the caller's floor is the
    lower bound (`radius`) and the upper bound (`range_filter`) is 1.0. The
    reverse order is rejected by Milvus at search time, and a floor passed as
    `range_filter` alone returns hits *below* it.
    """
    store = VectorStore(settings_for(tmp_path))
    client = _SearchingMilvus()

    store.search(client, collection="docs", query_vectors=[[1.0, 0.0]],
                 top_k=3, radius=0.8)

    params = client.search_params["params"]
    assert params == {"radius": 0.8, "range_filter": 1.0}
    assert client.search_params["metric_type"] == "COSINE"


def test_no_radius_keeps_milvus_defaults(tmp_path) -> None:
    store = VectorStore(settings_for(tmp_path))
    client = _SearchingMilvus()

    store.search(client, collection="docs", query_vectors=[[1.0, 0.0]], top_k=3)

    assert client.search_params["params"] == {}


class _ScoredMilvus(FakeMilvus):
    """Returns one hit at a known similarity."""

    def __init__(self, similarity: float) -> None:
        super().__init__([])
        self.similarity = similarity

    def search(self, *, collection_name, data, limit, output_fields, filter,
               search_params, consistency_level):
        class _Hit(dict):
            pass

        hit = _Hit(id="d1-0", distance=self.similarity,
                   entity={"doc_id": "d1", "chunk_index": 0, "content": "x",
                           "doc_name": "a.md", "metadata": {}})
        return [[hit]]


def test_distance_is_the_complement_of_cosine_similarity(tmp_path) -> None:
    """LightRAG compares distances (smaller is closer); Milvus reports COSINE
    similarity (larger is closer). Both are returned so a caller written
    against either convention reads the right number."""
    store = VectorStore(settings_for(tmp_path))

    chunk = store.search(_ScoredMilvus(0.82), collection="docs",
                         query_vectors=[[1.0, 0.0]], top_k=1)[0]

    assert chunk["score"] == pytest.approx(0.82)
    assert chunk["distance"] == pytest.approx(0.18)


def test_document_chunks_reports_no_distance(tmp_path) -> None:
    """A stored read-back was not a similarity search; distance stays null."""
    from rag_store.vector import contracts

    store = VectorStore(settings_for(tmp_path))
    client = FakeMilvus([{"id": "d-0", "doc_id": "d", "chunk_index": 0,
                          "content": "x", "metadata": {}}])

    chunk = contracts.RetrievedChunk.model_validate(
        store.document_chunks(client, "docs", "d")[0])

    assert chunk.distance is None


class _DimensionedMilvus(FakeMilvus):
    """Reports a 4-wide vector column and records whether `search` was reached."""

    def __init__(self) -> None:
        super().__init__([])
        self.searched = False

    def describe_collection(self, _name: str) -> dict:
        return {"fields": [{"name": "id"}, {"name": "content"},
                           {"name": "vector", "params": {"dim": 4}}]}

    def search(self, **_kwargs):
        self.searched = True
        return [[]]


def test_a_query_vector_of_the_wrong_width_is_a_caller_error(tmp_path) -> None:
    """A 3-wide query against a 4-wide collection used to reach Milvus, raise
    inside the segment and surface as a 502 carrying the engine's own error
    text. It is a caller mistake, so it is named before the query is sent."""
    store = VectorStore(settings_for(tmp_path))
    client = _DimensionedMilvus()

    with pytest.raises(VectorStoreError, match="dimension 3"):
        store.search(client, collection="docs", query_vectors=[[1.0, 0.0, 0.0]],
                     top_k=3)

    assert client.searched is False


def test_a_query_vector_of_the_right_width_still_searches(tmp_path) -> None:
    store = VectorStore(settings_for(tmp_path))
    client = _DimensionedMilvus()

    store.search(client, collection="docs", query_vectors=[[1.0, 0.0, 0.0, 0.0]],
                 top_k=3)

    assert client.searched is True


def test_list_collections_reports_the_database_it_was_opened_for(tmp_path) -> None:
    """`?database=` selects the database; the answer must say which one.

    The response echoed the *configured* default, so a member authorized for a
    second database listed it and was told it had read the first.
    """
    store = VectorStore(settings_for(tmp_path, milvus_database="apptest-database"))
    client = FakeMilvus([])

    assert store.list_collections(client, "perm_alpha")["database"] == "perm_alpha"
    # No explicit name: the configured default, unchanged from before.
    assert store.list_collections(client)["database"] == "apptest_database"
