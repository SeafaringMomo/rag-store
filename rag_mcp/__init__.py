"""MCP layer for SimpleRAG.

`rag_mcp` is a separate top-level package from `simplerag` by design: the MCP
services (vector / object) can be deployed, scaled and versioned independently
of the web workbench, and the workbench only ever talks to them through the
gateway over HTTP.

Layout (filled in during P2/P3):

    rag_mcp.sdk      shared SDK: auth middleware, audit, schema validation, metrics
    rag_mcp.vector   Milvus MCP service (chunk search / upsert / delete)
    rag_mcp.object   MinIO MCP service (object put / get / stat / presign)
    rag_mcp.gateway  top-level API gateway / MCP router: OAuth2.1, token checks, routing
"""

__version__ = "0.1.0"
