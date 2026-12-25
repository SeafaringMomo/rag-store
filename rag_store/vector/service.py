"""Milvus-backed vector store: collections, chunk persistence and retrieval.

The service owns the Milvus schema. Chunks carry their own provenance
(`title`, `url`, `page`, `metadata`) next to the text and vector, so a search
result is self-describing and the caller never has to join back to a database.

Schema evolution is additive and in place: a collection created by an earlier
version of the workbench is upgraded with nullable columns on first use, so
existing indexes keep working without a re-embed.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable, Sequence

from pymilvus import DataType, MilvusClient

from rag_store.sdk.settings import Settings, StorageEndpoints, load_settings

logger = logging.getLogger(__name__)

# Chunk text limit mirrors the pre-MCP schema; Milvus VARCHAR max is 65535.
CONTENT_MAX_LENGTH = 65535
DOC_NAME_MAX_LENGTH = 512
TITLE_MAX_LENGTH = 1024
URL_MAX_LENGTH = 2048

# Columns added after the first release. `nullable=True` is required by Milvus
# when adding a field to a collection that already holds rows.
EVOLVED_FIELDS: tuple[tuple[str, DataType, int], ...] = (
    ("title", DataType.VARCHAR, TITLE_MAX_LENGTH),
    ("url", DataType.VARCHAR, URL_MAX_LENGTH),
    ("page", DataType.INT64, 0),
    ("metadata", DataType.JSON, 0),
)

SEARCH_OUTPUT_FIELDS = ["doc_id", "doc_name", "chunk_index", "content",
                        "title", "url", "page", "metadata"]


class VectorStoreError(RuntimeError):
    """A storage failure the caller can act on (bad collection, dimension mismatch)."""


class CollectionNotFound(VectorStoreError):
    """The collection does not exist — a 404, not a bad parameter."""


class VectorStore:
    def __init__(self, settings: Settings | None = None,
                 endpoints: StorageEndpoints | None = None):
        self.settings = settings or load_settings()
        self.endpoints = endpoints or StorageEndpoints(self.settings)
        # Milvus opens a connection per client and, with `ensure_database`,
        # probes the database on the way in. Opening one per request would add
        # that round trip to every call, so they are cached by database name.
        self._clients: dict[str, MilvusClient] = {}

    def close(self) -> None:
        for client in self._clients.values():
            try:
                client.close()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                pass
        self._clients.clear()

    # ------------------------------------------------------------ client
    def client(self, *, database: str | None = None,
               timeout: float | None = None,
               ensure_database: bool = True) -> MilvusClient:
        """A client for one database.

        `database` is the isolation unit: a caller authorized for `db_a` must
        never reach `db_b`, and that check happens above this method. Passing
        `None` means "the configured default", which is the admin path.
        """
        name = database or self.endpoints.milvus_database() or "default"
        if timeout is None:
            cached = self._clients.get(name)
            if cached is not None:
                return cached
        kwargs: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        token = self.settings.milvus_token or None
        uri = self.endpoints.milvus_uri()
        client = MilvusClient(uri=uri, token=token, db_name=name, **kwargs)
        if name != "default" and ensure_database:
            try:
                client.list_collections()
            except Exception as exc:
                # The database may simply not exist yet: create it, then reconnect.
                logger.warning("Milvus database %r unavailable (%s); creating", name, exc)
                root = MilvusClient(uri=uri, token=token, **kwargs)
                try:
                    root.create_database(name, **kwargs)
                except Exception as create_exc:
                    logger.warning("Milvus database creation skipped name=%s error=%s",
                                   name, create_exc)
                client = MilvusClient(uri=uri, token=token, db_name=name, **kwargs)
        if timeout is None:
            self._clients[name] = client
        return client

    # -------------------------------------------------------- collections
    def ensure_collection(self, client: MilvusClient, collection: str,
                          dimension: int) -> dict:
        created = index_created = False
        if not client.has_collection(collection):
            schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
            schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=128)
            schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
            schema.add_field("doc_name", DataType.VARCHAR, max_length=DOC_NAME_MAX_LENGTH)
            schema.add_field("chunk_index", DataType.INT64)
            schema.add_field("content", DataType.VARCHAR, max_length=CONTENT_MAX_LENGTH)
            schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dimension)
            schema.add_field("title", DataType.VARCHAR, max_length=TITLE_MAX_LENGTH, nullable=True)
            schema.add_field("url", DataType.VARCHAR, max_length=URL_MAX_LENGTH, nullable=True)
            schema.add_field("page", DataType.INT64, nullable=True)
            schema.add_field("metadata", DataType.JSON, nullable=True)
            client.create_collection(collection_name=collection, schema=schema)
            created = True
            logger.info("Milvus collection created name=%s dimension=%d", collection, dimension)
        else:
            existing_dim = self.dimension(client, collection)
            if existing_dim and existing_dim != dimension:
                raise VectorStoreError(
                    f"Collection {collection} has dimension {existing_dim}; "
                    f"the supplied vectors are {dimension}-dimensional")
            self._upgrade_schema(client, collection)
            dimension = dimension or existing_dim

        if not client.list_indexes(collection, field_name="vector"):
            index_params = client.prepare_index_params()
            index_params.add_index(field_name="vector", index_type="AUTOINDEX",
                                   metric_type="COSINE")
            client.create_index(collection_name=collection, index_params=index_params)
            index_created = True
            logger.info("Milvus vector index created name=%s", collection)
        client.load_collection(collection)
        return {"collection": collection, "created": created,
                "index_created": index_created, "loaded": True,
                "dimension": dimension}

    def _upgrade_schema(self, client: MilvusClient, collection: str) -> None:
        """Add post-1.0 nullable columns to a collection created by older code."""
        present = set(self.fields(client, collection))
        for name, dtype, max_length in EVOLVED_FIELDS:
            if name in present:
                continue
            params: dict[str, Any] = {"nullable": True}
            if dtype == DataType.VARCHAR:
                params["max_length"] = max_length
            try:
                client.add_collection_field(collection, name, dtype, **params)
                logger.info("Milvus field added collection=%s field=%s", collection, name)
            except Exception as exc:
                # Not fatal: searches degrade to empty metadata for old collections.
                logger.warning("Milvus field add skipped collection=%s field=%s error=%s",
                               collection, name, exc)

    def describe(self, client: MilvusClient, collection: str) -> dict:
        if not client.has_collection(collection):
            raise CollectionNotFound(f"collection {collection!r} does not exist")
        description = client.describe_collection(collection)
        fields = [f.get("name") for f in description.get("fields", [])]
        return {"name": collection, "dimension": self.dimension(client, collection),
                "row_count": self.row_count(client, collection), "loaded": True,
                "fields": fields}

    def drop_collection(self, client: MilvusClient, collection: str) -> dict:
        """Delete a collection and everything in it.

        Irreversible, so it is its own call rather than a flag on ensure: a
        caller that mistypes `collection_ensure` must not be able to destroy a
        collection, and one that mistypes `drop` gets a 404 instead.
        """
        if not client.has_collection(collection):
            raise CollectionNotFound(f"collection {collection!r} does not exist")
        try:
            client.drop_collection(collection_name=collection)
        except Exception as exc:
            raise VectorStoreError(f"Milvus drop failed for {collection!r}: {exc}") from exc
        logger.warning("Milvus collection dropped name=%s", collection)
        return {"collection": collection, "dropped": True}

    def row_count(self, client: MilvusClient, collection: str) -> int:
        """Rows visible right now.

        `get_collection_stats()` only counts flushed data, so a freshly written
        document reads as 0 rows until the next flush; an aggregate `count(*)`
        query sees inserted-but-unflushed rows and is correct in both cases.
        """
        try:
            rows = client.query(collection_name=collection, filter='',
                                output_fields=["count(*)"], timeout=10,
                                consistency_level="Strong")
            if rows:
                value = rows[0].get("count(*)", rows[0].get("count"))
                if value is not None:
                    return int(value)
        except Exception as exc:
            logger.debug("count(*) unavailable for %s (%s); falling back to stats", collection, exc)
        try:
            return int(client.get_collection_stats(collection).get("row_count", 0))
        except Exception:
            return 0

    def fields(self, client: MilvusClient, collection: str) -> list[str]:
        description = client.describe_collection(collection)
        return [str(f.get("name")) for f in description.get("fields", [])]

    def dimension(self, client: MilvusClient, collection: str) -> int:
        try:
            description = client.describe_collection(collection)
        except Exception:
            return 0
        for field in description.get("fields", []):
            if field.get("name") == "vector":
                try:
                    return int((field.get("params") or {}).get("dim", 0))
                except (TypeError, ValueError):
                    return 0
        return 0

    def list_collections(self, client: MilvusClient,
                         database: str | None = None) -> dict:
        """Collections in `database` (the one `client` was opened for).

        `database` is reported back to the caller so a member who was
        authorized for one database can verify which one answered. It must be
        the database the client was built for, not the configured default:
        the two differ whenever the request named its target with
        `?database=`, and the old answer told every caller "apptest_database"
        regardless of what it had just listed.
        """
        return {"names": sorted(client.list_collections()),
                "database": (database or self.endpoints.milvus_database()
                             or "default")}

    # ------------------------------------------------------------ write
    def upsert_chunks(self, client: MilvusClient, *, collection: str, document_id: str,
                      chunks: Sequence[str], vectors: Sequence[Sequence[float]],
                      title: str = "", url: str = "", page: int | None = None,
                      doc_name: str = "", embedding_model: str = "",
                      section: str | None = None,
                      pages: Sequence[int | None] | None = None,
                      sections: Sequence[str | None] | None = None,
                      replace: bool = False) -> dict:
        if not chunks:
            raise VectorStoreError("chunks must not be empty")
        if len(chunks) != len(vectors):
            raise VectorStoreError(
                f"{len(chunks)} chunks but {len(vectors)} vectors")
        dimensions = {len(v) for v in vectors}
        if len(dimensions) != 1:
            raise VectorStoreError("vectors have inconsistent dimensions")
        dimension = dimensions.pop()

        if pages is not None and len(pages) != len(chunks):
            raise VectorStoreError(f"{len(chunks)} chunks but {len(pages)} page numbers")
        if sections is not None and len(sections) != len(chunks):
            raise VectorStoreError(f"{len(chunks)} chunks but {len(sections)} sections")

        self.ensure_collection(client, collection, dimension)
        rows = []
        for index, (text, vector) in enumerate(zip(chunks, vectors)):
            # Per-chunk provenance wins over the document-wide fallback: a chunk
            # from page 12 under heading "3.2" must not be labelled with the
            # document's first page.
            chunk_page = pages[index] if pages is not None else page
            chunk_section = sections[index] if sections is not None else section
            rows.append({
                "id": f"{document_id}-{index}",
                "doc_id": document_id,
                "doc_name": (doc_name or title)[:DOC_NAME_MAX_LENGTH],
                "chunk_index": index,
                "content": text[:CONTENT_MAX_LENGTH],
                "vector": list(vector),
                "title": (title or "")[:TITLE_MAX_LENGTH] or None,
                "url": (url or "")[:URL_MAX_LENGTH] or None,
                "page": chunk_page,
                "metadata": {"embedding_model": embedding_model,
                             "section": chunk_section, "chunk_index": index},
            })
        try:
            if replace:
                # Upsert the new rows, then drop stale trailing chunk indexes so a
                # re-chunk with fewer chunks does not leave orphans behind.
                client.upsert(collection_name=collection, data=rows)
                client.delete(collection_name=collection,
                              filter=f'doc_id == "{document_id}" and chunk_index >= {len(rows)}')
            else:
                client.insert(collection_name=collection, data=rows)
        except Exception as exc:
            raise VectorStoreError(f"Milvus write failed: {exc}") from exc
        logger.info("Milvus vectors written collection=%s doc_id=%s rows=%d replace=%s",
                    collection, document_id, len(rows), replace)
        return {"collection": collection, "document_id": document_id,
                "written": len(rows), "replace": replace, "dimension": dimension}

    def document_chunks(self, client: MilvusClient, collection: str,
                        document_id: str) -> list[dict]:
        """Every stored chunk of one document, in chunk order.

        Used to carry page/section across a re-index, so the call returns the
        same shape `search` does for the fields that matter here.
        """
        if not client.has_collection(collection):
            return []
        present = set(self.fields(client, collection))
        # `doc_name` must be in this list: it is its own Milvus column, so
        # omitting it here is what blanked it out even though the fallback below
        # reads it correctly.
        output_fields = [f for f in ("id", "doc_id", "doc_name", "chunk_index", "content",
                                     "title", "url", "page", "metadata")
                         if f in present]
        rows = client.query(
            collection_name=collection,
            filter=f'doc_id == "{document_id}"',
            output_fields=output_fields,
            limit=10000,
            consistency_level="Strong")
        chunks = []
        for row in rows or []:
            metadata = row.get("metadata") or {}
            if not isinstance(metadata, dict):
                metadata = {}
            chunks.append({
                "chunk_id": str(row.get("id") or ""),
                "document_id": str(row.get("doc_id") or document_id),
                "content": str(row.get("content") or ""),
                "title": str(row.get("title") or ""),
                "url": row.get("url") or None,
                "page": row.get("page"),
                "chunk_index": int(row.get("chunk_index") or 0),
                "score": 0.0,
                "metadata": {
                    # `doc_name` is a column of its own, not part of the JSON:
                    # reading it back out of `metadata` yielded an empty string
                    # and made a chunks_list round trip lossy. `collection` is
                    # the argument, never stored, so the same applies.
                    "doc_name": str(row.get("doc_name") or ""),
                    "section": metadata.get("section"),
                    "chunk_index": int(row.get("chunk_index") or 0),
                    "embedding_model": str(metadata.get("embedding_model") or ""),
                    "collection": collection,
                    "extra": {},
                },
            })
        return sorted(chunks, key=lambda item: item["chunk_index"])

    def delete_chunks(self, client: MilvusClient, *, collection: str,
                      document_id: str) -> dict:
        if not client.has_collection(collection):
            raise CollectionNotFound(f"collection {collection!r} does not exist")
        try:
            client.delete(collection_name=collection,
                          filter=f'doc_id == "{document_id}"')
        except Exception as exc:
            raise VectorStoreError(f"Milvus delete failed: {exc}") from exc
        logger.info("Milvus vectors deleted collection=%s doc_id=%s", collection, document_id)
        return {"collection": collection, "document_id": document_id, "deleted": True}

    def backfill_metadata(self, client: MilvusClient, *, collection: str,
                          document_id: str, items: Iterable[dict]) -> dict:
        """Fill title/url/page on already-indexed chunks without re-embedding.

        Uses Milvus `partial_update`, so the vector and text columns are left
        untouched: this never rewrites embeddings, which is why it is cheap.
        """
        present = set(self.fields(client, collection))
        updatable = present & {name for name, _, _ in EVOLVED_FIELDS}
        if not updatable:
            raise VectorStoreError(
                f"collection {collection!r} has no metadata columns to backfill")
        requested = updated = 0
        for item in items:
            requested += 1
            row: dict[str, Any] = {"id": str(item["chunk_id"])}
            if "title" in present and item.get("title") is not None:
                row["title"] = str(item["title"])[:TITLE_MAX_LENGTH]
            if "url" in present and item.get("url") is not None:
                row["url"] = str(item["url"])[:URL_MAX_LENGTH]
            if "page" in present and item.get("page") is not None:
                row["page"] = int(item["page"])
            if len(row) < 2:  # only the primary key -> nothing to update
                continue
            try:
                client.upsert(collection_name=collection, data=[row],
                              partial_update=True)
                updated += 1
            except Exception as exc:
                logger.warning("Milvus metadata backfill failed chunk=%s error=%s",
                               item.get("chunk_id"), exc)
        return {"collection": collection, "requested": requested, "updated": updated}

    # ------------------------------------------------------------ read
    def search(self, client: MilvusClient, *, collection: str,
               query_vectors: Sequence[Sequence[float]], top_k: int,
               filter: str | None = None, radius: float | None = None) -> list[dict]:
        if not client.has_collection(collection):
            return []
        # A vector of the wrong width is a caller mistake, not an upstream
        # failure. Left to Milvus it raised inside the search and surfaced as a
        # 502 carrying the segment's internal error text; comparing here names
        # the collection's dimension in a 422 the caller can act on.
        dimension = self.dimension(client, collection)
        if dimension:
            for vector in query_vectors:
                if len(vector) != dimension:
                    raise VectorStoreError(
                        f"query_vector has dimension {len(vector)}; collection "
                        f"{collection!r} was created with {dimension}")
        present = set(self.fields(client, collection))
        output_fields = [f for f in SEARCH_OUTPUT_FIELDS if f in present]
        # Milvus range search takes two bounds and asserts `range_filter >
        # radius`. With COSINE, the reported value is similarity (higher is more
        # similar), so the caller's floor is `radius` — the *lower* bound — and
        # `range_filter` is the upper bound, which for cosine similarity is 1.0.
        # Swapping them keeps hits *below* the floor and Milvus rejects the
        # combination outright when the floor exceeds 1.0.
        params: dict[str, float] = {}
        if radius is not None:
            params["radius"] = float(radius)
            params["range_filter"] = 1.0
        # Strong consistency: each tool call opens its own Milvus connection, and
        # a Bounded read from a fresh connection uses a timestamp taken before the
        # previous call's unflushed write, so a chunk written a moment ago would be
        # invisible. Within one process this is cheap; it is the price of making
        # write-then-search work across separate gateway requests.
        results = client.search(
            collection_name=collection, data=[list(v) for v in query_vectors],
            limit=top_k, output_fields=output_fields, filter=filter or "",
            search_params={"metric_type": "COSINE", "params": params},
            consistency_level="Strong")
        chunks: list[dict] = []
        for hits in results:
            for hit in hits:
                entity = dict(hit.get("entity") or {})
                document_id = str(entity.get("doc_id") or "")
                metadata = entity.get("metadata") or {}
                if not isinstance(metadata, dict):
                    metadata = {}
                chunk_index = int(entity.get("chunk_index") or metadata.get("chunk_index") or 0)
                score = float(hit.get("distance") or 0.0)
                chunks.append({
                    "chunk_id": str(hit.get("id") or f"{document_id}-{chunk_index}"),
                    "document_id": document_id,
                    "content": str(entity.get("content") or ""),
                    "title": str(entity.get("title") or entity.get("doc_name") or ""),
                    "url": entity.get("url") or None,
                    "page": entity.get("page"),
                    "chunk_index": chunk_index,
                    # Milvus reports COSINE as similarity: larger is closer.
                    # `score` keeps that; `distance` is its complement so a
                    # caller written against LightRAG can compare either way.
                    "score": score,
                    "distance": 1.0 - score,
                    "metadata": {
                        "doc_name": str(entity.get("doc_name") or ""),
                        "section": metadata.get("section"),
                        "chunk_index": chunk_index,
                        "embedding_model": str(metadata.get("embedding_model") or ""),
                        "collection": collection,
                        "extra": {k: v for k, v in entity.items()
                                  if k not in {"doc_id", "doc_name", "chunk_index",
                                               "content", "title", "url", "page", "metadata"}},
                    },
                })
        return chunks

    def health(self) -> dict:
        uri = self.endpoints.milvus_uri()
        database = self.endpoints.milvus_database() or "default"
        try:
            # Same provisioning rule as a real call: a database named in `.env`
            # that does not exist yet is created, so a fresh install reports
            # "connected" rather than "database not found".
            client = self.client(timeout=5)
            collections = sorted(client.list_collections())
            return {"status": "connected", "uri": uri, "database": database,
                    "collections": collections}
        except Exception as exc:
            return {"status": "error", "uri": uri, "database": database,
                    "error": str(exc)[:300]}
