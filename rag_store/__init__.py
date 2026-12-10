"""REST-first storage gateway over Milvus, MinIO and Neo4j.

`rag_store` is a standalone service: a RAG application reaches it over HTTP
through the gateway and never imports it. See `INTERFACE.md` for the contract.

Layout:

    rag_store.sdk      auth, audit, settings, validation, metrics
    rag_store.vector   Milvus backend (chunk vectors)
    rag_store.object   MinIO backend (objects and presigned transfers)
    rag_store.graph    Neo4j backend (entities and :DIRECTED edges)
    rag_store.rest     /v1 REST surface — the primary protocol
    rag_store.gateway  assembly, OAuth 2.1, health, metrics; MCP mounts optional
"""

__version__ = "0.2.0"
