"""Prometheus metrics shared by every backend and protocol surface.

The registry is per-process and module-level: one gateway process serving three
backends over REST and MCP exposes a single `/metrics` endpoint covering all.
"""
from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client import CONTENT_TYPE_LATEST

# `render()` calls `generate_latest`, which emits the Prometheus text format, not
# OpenMetrics — so the plain-content-type constant is the matching one. Declaring
# the OpenMetrics type would make scrapers look for a `# EOF` the body lacks.
# `main.py` read a `CONTENT_TYPE` that was never defined here, so `/metrics`
# raised AttributeError and answered 500.
CONTENT_TYPE = CONTENT_TYPE_LATEST

# Own registry: importing this module never pollutes the default one, and tests
# can construct counters repeatedly without duplicate-registration errors.
REGISTRY = CollectorRegistry()

TOOL_CALLS = Counter(
    "rag_store_tool_calls_total",
    "MCP tool invocations",
    labelnames=("server", "tool", "status"),
    registry=REGISTRY,
)
TOOL_LATENCY = Histogram(
    "rag_store_tool_latency_seconds",
    "MCP tool latency",
    labelnames=("server", "tool"),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
    registry=REGISTRY,
)
AUTH_FAILURES = Counter(
    "rag_store_auth_failures_total",
    "Rejected authentication / authorization attempts",
    labelnames=("reason",),
    registry=REGISTRY,
)
SCHEMA_VIOLATIONS = Counter(
    "rag_store_schema_violations_total",
    "Tool results that failed output schema validation",
    labelnames=("server", "tool"),
    registry=REGISTRY,
)
HTTP_REQUESTS = Counter(
    "rag_store_http_requests_total",
    "HTTP requests handled by the gateway",
    labelnames=("path", "method", "status"),
    registry=REGISTRY,
)

STATUS_OK = "ok"
STATUS_ERROR = "error"       # deliberate ToolError / expected failure
STATUS_CRASH = "crash"       # unexpected exception
STATUS_DENIED = "denied"     # authorization failure before execution


def render() -> bytes:
    """Prometheus text exposition, suitable for a `/metrics` response body."""
    return generate_latest(REGISTRY)
