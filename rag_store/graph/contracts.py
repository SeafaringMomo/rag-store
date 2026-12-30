"""Wire contracts for the graph (Neo4j) backend.

The schema is LightRAG's, not ours: nodes carry their identifier in
`entity_id`, every node has the workspace label, and edges are `:DIRECTED` with
`description` / `keywords` / `weight` / `source_id`. Keeping these names means
an application that already writes the graph through LightRAG can read and
extend it through the gateway without a migration.

Only the properties LightRAG defines are promoted to typed fields. Anything
else a writer puts on a node or edge is preserved in `extra` and round-trips
unchanged, so the gateway is not a lossy view of the graph.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class GraphHealth(BaseModel):
    """Connectivity plus counts, scoped to one workspace.

    `node_count` and `edge_count` are both counted inside `workspace`'s label.
    They used to be counted differently — nodes by label, edges across the whole
    database — so a workspace with one edge reported 293 when the database held
    that many in total. `workspaces` lists the labels the same query could see,
    which is how a client notices that the workspace it writes with
    (`lightrag`) is not the one the gateway defaults to (`base`).
    """

    status: Literal["connected", "error"]
    uri: str = ""
    database: str = ""
    workspace: str = ""
    node_count: int = 0
    edge_count: int = 0
    workspaces: list[str] = Field(default_factory=list,
                                  description="Labels present in this database")
    error: str | None = None


class GraphNode(BaseModel):
    """One entity.

    `entity_id` is the identifier the graph is keyed on; `labels` lists every
    node label so a caller can see whether it also carries a type label (e.g.
    `person`), which LightRAG does not require but does preserve.
    """

    entity_id: str = Field(description="Identifier the node is keyed on")
    labels: list[str] = Field(default_factory=list,
                              description="Node labels, workspace label included")
    entity_type: str = Field(default="", description="Category, as LightRAG stores it")
    description: str = ""
    source_id: str = ""
    file_path: str = ""
    extra: dict[str, Any] = Field(
        default_factory=dict,
        description="Properties with no typed field; preserved verbatim")


class GraphEdge(BaseModel):
    source: str = Field(description="entity_id of the source node")
    target: str = Field(description="entity_id of the target node")
    description: str = ""
    keywords: str = ""
    weight: float = 0.0
    source_id: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class GraphNodeList(BaseModel):
    workspace: str
    count: int = 0
    truncated: bool = False
    next_cursor: str | None = None
    nodes: list[GraphNode] = Field(default_factory=list)


class GraphEdgeList(BaseModel):
    workspace: str
    count: int = 0
    truncated: bool = False
    next_cursor: str | None = None
    edges: list[GraphEdge] = Field(default_factory=list)


class NeighborEdge(BaseModel):
    neighbor: str
    direction: Literal["out", "in", "both"]
    edge: GraphEdge


class NeighborList(BaseModel):
    workspace: str
    entity_id: str
    count: int = 0
    truncated: bool = False
    neighbors: list[NeighborEdge] = Field(default_factory=list)


class GraphSubgraph(BaseModel):
    """A node, its neighbours, and the edges between them — one round trip."""

    workspace: str
    entity_id: str
    depth: int = 1
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    truncated: bool = False


class GraphSearchHit(BaseModel):
    """One match.

    `score` is a match rank, not a similarity: `1.0` when the query occurs in
    `entity_id`, `0.5` when it occurs only in `description`.
    """

    entity_id: str
    score: float = Field(default=0.0,
                         description="1.0 for an entity_id match, 0.5 for a description match")
    entity_type: str = ""
    description: str = ""


class GraphSearchResult(BaseModel):
    """Substring search over `entity_id` and `description`.

    `total` is the number of hits in this response and equals `len(hits)`;
    `truncated` says whether more nodes matched than `limit` allowed. Paging is
    not offered — narrow the query instead.
    """

    workspace: str
    query: str
    total: int = Field(default=0, description="Number of hits returned, equal to len(hits)")
    truncated: bool = Field(default=False,
                            description="More nodes matched than `limit`")
    hits: list[GraphSearchHit] = Field(default_factory=list)


class _PassthroughExtra(BaseModel):
    """Fold unknown keys into `extra` instead of dropping them.

    This module's contract is that anything beyond the LightRAG-defined
    properties survives a round trip through `extra`. Pydantic's default drops
    unknown keys silently, so a writer's `confidence` vanished while the
    response said the write succeeded. Folding here keeps the documented
    promise without a per-call schema.
    """

    @model_validator(mode="before")
    @classmethod
    def _fold_unknown(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        known = set(cls.model_fields)
        extra = data.get("extra")
        merged = dict(extra) if isinstance(extra, dict) else {}
        for key, value in data.items():
            if key not in known:
                merged[key] = value
        folded = {k: v for k, v in data.items() if k in known}
        if merged:
            folded["extra"] = merged
        return folded


class NodeUpsert(_PassthroughExtra):
    entity_id: str
    entity_type: str = ""
    description: str = ""
    source_id: str = ""
    file_path: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class EdgeUpsert(_PassthroughExtra):
    source: str
    target: str
    description: str = ""
    keywords: str = ""
    weight: float = 0.0
    source_id: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class GraphWriteResult(BaseModel):
    workspace: str
    nodes_written: int = 0
    edges_written: int = 0


class GraphDeleteResult(BaseModel):
    workspace: str
    removed: int = 0


class GraphSourceDeleteResult(BaseModel):
    """What `DELETE /v1/graph/source/{source_id}` removed.

    Counts are the nodes that carried this `source_id` and the relationships
    incident to them, both already deleted by the time this is built. An
    empty result (`0`, `0`) is a successful no-op, not a `404`: the document
    may never have produced entities, or may have been deleted before.
    """

    workspace: str
    source_id: str
    nodes_deleted: int = 0
    edges_deleted: int = 0
