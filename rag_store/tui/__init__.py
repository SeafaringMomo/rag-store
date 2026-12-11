"""A terminal client for the rag-store gateway.

The gateway is the product; this is an operator tool that talks to it over
`/v1`. It is importable without `textual` being installed only up to the
`StoreClient` layer — the app itself needs the `[tui]` extra.
"""
from __future__ import annotations

__all__ = ["StoreClient", "Connection", "GatewayError", "Health"]
