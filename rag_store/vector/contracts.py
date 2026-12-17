"""Wire contracts for the vector (Milvus) MCP service.

These pydantic models are the public API of the service: they become the tool
input JSON Schema advertised by MCP and the validated shape of every result.
The retrieval payload is the one the product promises — chunk list with
`chunk_id`, text, `document_id`, title/url and page metadata.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ChunkMetadata(BaseModel):
    """Everything about a chunk that is not its text or its score."""

    doc_name: str = ""
    section: str | None = None
    chunk_index: int = 0
    embedding_model: str = ""
    collection: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class RetrievedChunk(BaseModel):
    """One retrieval hit.

    `page` is optional: documents converted before page tracking existed have no
    page information, and the contract degrades instead of failing.
    """

    chunk_id: str = Field(description="Stable chunk identifier, `<document_id>-<chunk_index>`")
    document_id: str = Field(description="Identifier of the parent document")
    content: str = Field(description="Chunk text")
    title: str = Field(default="", description="Document title (falls back to the file name)")
    url: str | None = Field(default=None, description="Origin of the document, e.g. a MinIO URI")
    page: int | None = Field(default=None, description="1-based page number when known")
    chunk_index: int = 0
    score: float = Field(
        default=0.0, description="COSINE similarity; larger is closer")
    distance: float | None = Field(
        default=None,
        description="LightRAG-style distance, `1 - score`; smaller is closer. "
                    "Null when the hit did not come from a similarity search")
    metadata: ChunkMetadata = Field(default_factory=ChunkMetadata)


class SearchQuery(BaseModel):
    collection: str
    top_k: int
    filter: str | None = None
    radius: float | None = Field(
        default=None, description="Minimum COSINE similarity the caller asked for")


class DocumentChunks(BaseModel):
    """Every chunk of one document, ordered by `chunk_index`."""
    collection: str
    document_id: str
    count: int = 0
    chunks: list[RetrievedChunk] = Field(default_factory=list)


class SearchResult(BaseModel):
    chunks: list[RetrievedChunk]
    total: int
    query: SearchQuery


class CollectionInfo(BaseModel):
    name: str
    dimension: int = 0
    row_count: int = 0
    loaded: bool = False
    fields: list[str] = Field(default_factory=list)


class CollectionList(BaseModel):
    names: list[str] = Field(default_factory=list)
    database: str = "default"


class EnsureCollectionResult(BaseModel):
    collection: str
    created: bool = False
    index_created: bool = False
    loaded: bool = False
    dimension: int = 0


class UpsertResult(BaseModel):
    collection: str
    document_id: str
    written: int = 0
    replace: bool = False
    dimension: int = 0


class DeleteResult(BaseModel):
    collection: str
    document_id: str
    deleted: bool = False


class DropCollectionResult(BaseModel):
    """Irreversible: the collection and every vector in it are gone."""

    collection: str
    dropped: bool = False


class BackfillItem(BaseModel):
    chunk_id: str
    title: str | None = None
    url: str | None = None
    page: int | None = None
    section: str | None = None


class BackfillResult(BaseModel):
    collection: str
    requested: int = 0
    updated: int = 0


class VectorHealth(BaseModel):
    status: Literal["connected", "error"]
    uri: str = ""
    database: str = "default"
    collections: list[str] = Field(default_factory=list)
    error: str | None = None
