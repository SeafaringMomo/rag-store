"""MCP adapter: the graph backend, exposed as tools.

MCP is a compatibility surface here, not the primary protocol. The tools wrap
the same `GraphStore` calls `/v1/graph` serves, so the two cannot drift, and
they exist so MCP-native clients can explore a graph the REST API already
owns.
"""
from __future__ import annotations

import logging

from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from rag_store.graph import contracts
from rag_store.graph.service import GraphStore, GraphStoreError
from rag_store.sdk import validation
from rag_store.sdk.audit import AuditLog
from rag_store.sdk.auth import (SCOPE_READ, SCOPE_WRITE, ScopeGuardMiddleware,
                                StaticTokenVerifier)
from rag_store.sdk.middleware import AuditMiddleware
from rag_store.sdk.settings import Settings, load_settings

logger = logging.getLogger(__name__)

SERVER_NAME = "graph"

TOOL_SCOPES = {
    "health": SCOPE_READ,
    "graph_node_get": SCOPE_READ,
    "graph_nodes_list": SCOPE_READ,
    "graph_edges_list": SCOPE_READ,
    "graph_neighbors": SCOPE_READ,
    "graph_subgraph": SCOPE_READ,
    "graph_search": SCOPE_READ,
    "graph_nodes_upsert": SCOPE_WRITE,
    "graph_edges_upsert": SCOPE_WRITE,
    "graph_node_delete": SCOPE_WRITE,
    "graph_edge_delete": SCOPE_WRITE,
    "graph_source_delete": SCOPE_WRITE,
}


def _fail(exc: Exception) -> ToolError:
    if isinstance(exc, (GraphStoreError, validation.ValidationFailure, ValueError)):
        return ToolError(str(exc))
    return ToolError(f"{type(exc).__name__}: {exc}")


def build_server(settings: Settings | None = None,
                 audit: AuditLog | None = None,
                 token_verifier: TokenVerifier | None = None) -> MCPServer:
    settings = settings or load_settings()
    audit = audit or AuditLog(settings.audit_database)
    store = GraphStore(settings)
    oauth_mode = settings.auth_mode.lower() == "oauth"

    server = MCPServer(
        name="rag-store-graph",
        title="Knowledge graph store",
        description="Neo4j entities and relationships keyed by entity_id.",
        instructions=(
            "Read with graph_search for a name/description match, graph_neighbors "
            "for a node's immediate relations, and graph_subgraph for a bounded "
            "neighbourhood. Write entities with graph_nodes_upsert and relations "
            "with graph_edges_upsert; both are idempotent merges."),
        version=settings.service_version,
        auth=AuthSettings(
            issuer_url=settings.base_url,
            resource_server_url=f"{settings.base_url}/mcp/{SERVER_NAME}",
            validate_token_resource=False),
        token_verifier=(token_verifier if oauth_mode
                        else StaticTokenVerifier(settings.dev_token,
                                                 settings.dev_scope_list)),
        middleware=[
            AuditMiddleware(SERVER_NAME, audit),
            ScopeGuardMiddleware(TOOL_SCOPES, SERVER_NAME, allow_anonymous=not oauth_mode),
        ],
    )

    # ------------------------------------------------------------- read
    @server.tool()
    def health() -> contracts.GraphHealth:
        """Connectivity plus node and edge counts for the configured workspace.

        Both counts are scoped to that workspace; `workspaces` lists the labels
        this database holds, which is how a caller notices that the label it
        writes with is not the one the gateway defaults to.
        """
        return validation.validate_output(contracts.GraphHealth, store.health(),
                                          server=SERVER_NAME, tool="health")

    @server.tool()
    def graph_node_get(entity_id: str,
                       workspace: str | None = None) -> contracts.GraphNode:
        """One entity by its `entity_id`."""
        try:
            node = store.get_node(validation.entity_id(entity_id),
                                  workspace=workspace)
            if node is None:
                raise ToolError(f"no node with entity_id {entity_id!r}")
            return validation.validate_output(contracts.GraphNode, node,
                                              server=SERVER_NAME, tool="graph_node_get")
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_nodes_list(entity_type: str = "", limit: int = 100,
                         cursor: str = "",
                         order: str = "entity_id",
                         workspace: str | None = None) -> contracts.GraphNodeList:
        """A page of entities.

        `order="entity_id"` (default) pages with `next_cursor`;
        `order="degree"` lists the most connected first and returns no cursor.
        """
        try:
            payload = store.list_nodes(entity_type=entity_type,
                                       limit=validation.bounded_limit(limit),
                                       cursor=cursor, order=order,
                                       workspace=workspace)
            return contracts.GraphNodeList.model_validate(payload)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_edges_list(limit: int = 100, cursor: str = "",
                         workspace: str | None = None) -> contracts.GraphEdgeList:
        """A page of `:DIRECTED` relationships."""
        try:
            payload = store.list_edges(limit=validation.bounded_limit(limit),
                                       cursor=cursor, workspace=workspace)
            return contracts.GraphEdgeList.model_validate(payload)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_neighbors(entity_id: str, limit: int = 100,
                        workspace: str | None = None) -> contracts.NeighborList:
        """Every relationship touching an entity, with its direction."""
        try:
            payload = store.neighbors(validation.entity_id(entity_id),
                                      limit=validation.bounded_limit(limit),
                                      workspace=workspace)
            return contracts.NeighborList.model_validate(payload)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_subgraph(entity_id: str, depth: int = 1, limit: int = 200,
                       workspace: str | None = None) -> contracts.GraphSubgraph:
        """An entity and everything within `depth` hops, with the edges between."""
        try:
            payload = store.subgraph(validation.entity_id(entity_id),
                                     depth=validation.bounded_depth(depth),
                                     limit=validation.bounded_limit(limit, maximum=1000),
                                     workspace=workspace)
            return contracts.GraphSubgraph.model_validate(payload)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_search(query: str, limit: int = 20,
                     workspace: str | None = None) -> contracts.GraphSearchResult:
        """Entities whose id or description contains `query` (case-insensitive)."""
        try:
            text = validation.non_empty_text(query, "query", 512)
            payload = store.search(text, limit=validation.bounded_limit(limit, maximum=100),
                                   workspace=workspace)
            return contracts.GraphSearchResult.model_validate(payload)
        except Exception as exc:
            raise _fail(exc) from exc

    # ------------------------------------------------------------ write
    @server.tool()
    def graph_nodes_upsert(nodes: list[dict],
                           workspace: str | None = None) -> contracts.GraphWriteResult:
        """Merge entities by `entity_id`; unknown properties are preserved."""
        try:
            if not nodes:
                raise validation.ValidationFailure("nodes must not be empty")
            parsed = [contracts.NodeUpsert.model_validate(n).model_dump() for n in nodes]
            written = store.upsert_nodes(parsed, workspace=workspace)
            return contracts.GraphWriteResult(
                workspace=store.label_for(workspace), nodes_written=written)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_edges_upsert(edges: list[dict],
                           workspace: str | None = None) -> contracts.GraphWriteResult:
        """Merge `:DIRECTED` relations; both endpoints must already exist."""
        try:
            if not edges:
                raise validation.ValidationFailure("edges must not be empty")
            parsed = [contracts.EdgeUpsert.model_validate(e).model_dump() for e in edges]
            written = store.upsert_edges(parsed, workspace=workspace)
            return contracts.GraphWriteResult(
                workspace=store.label_for(workspace), edges_written=written)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_node_delete(entity_id: str,
                          workspace: str | None = None) -> contracts.GraphDeleteResult:
        """Delete an entity and its edges."""
        try:
            removed = store.delete_node(validation.entity_id(entity_id),
                                        workspace=workspace)
            return contracts.GraphDeleteResult(workspace=store.label_for(workspace),
                                               removed=removed)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_edge_delete(source: str, target: str,
                          workspace: str | None = None) -> contracts.GraphDeleteResult:
        """Delete the relation from `source` to `target`."""
        try:
            removed = store.delete_edge(validation.entity_id(source),
                                        validation.entity_id(target),
                                        workspace=workspace)
            return contracts.GraphDeleteResult(workspace=store.label_for(workspace),
                                               removed=removed)
        except Exception as exc:
            raise _fail(exc) from exc

    @server.tool()
    def graph_source_delete(source_id: str,
                            workspace: str | None = None
                            ) -> contracts.GraphSourceDeleteResult:
        """Delete every entity one document contributed, and their edges.

        The counterpart of `graph_nodes_upsert`: a document's entities carry
        its id in `source_id`, and removing the document has to remove exactly
        those. An unknown source deletes nothing and is not an error.
        """
        try:
            payload = store.delete_by_source(
                validation.source_id(source_id), workspace=workspace)
            return contracts.GraphSourceDeleteResult.model_validate(payload)
        except Exception as exc:
            raise _fail(exc) from exc

    logger.info("graph MCP service ready auth_mode=%s uri=%s",
                settings.auth_mode, settings.neo4j_uri)
    return server
