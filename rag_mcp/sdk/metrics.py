"""Prometheus metrics shared by every MCP service.

The registry is per-process and module-level: one gateway process serving both
MCP services exposes a single `/metrics` endpoint covering all of them.
"""
from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

# Own registry: importing this module never pollutes the default one, and tests
# can construct counters repeatedly without duplicate-registration errors.
REGISTRY = CollectorRegistry()

TOOL_CALLS = Counter(
    "mcp_tool_calls_total",
    "MCP tool invocations",
    labelnames=("server", "tool", "status"),
    registry=REGISTRY,
)
TOOL_LATENCY = Histogram(
    "mcp_tool_latency_seconds",
    "MCP tool latency",
    labelnames=("server", "tool"),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
    registry=REGISTRY,
)
AUTH_FAILURES = Counter(
    "mcp_auth_failures_total",
    "Rejected authentication / authorization attempts",
    labelnames=("reason",),
    registry=REGISTRY,
)
SCHEMA_VIOLATIONS = Counter(
    "mcp_schema_violations_total",
    "Tool results that failed output schema validation",
    labelnames=("server", "tool"),
    registry=REGISTRY,
)
HTTP_REQUESTS = Counter(
    "mcp_http_requests_total",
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
