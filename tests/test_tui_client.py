"""The TUI's HTTP layer: the error contract from docs/TUI-DESIGN.md §6.

These pin the mapping a screen relies on — `GatewayError.kind` — so a change to
the gateway's error body surfaces here rather than as a wrong banner later.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tui_fakes import FakeGateway, error_body, make_client  # noqa: E402

from rag_store.tui.client import Connection, GatewayError, StoreClient  # noqa: E402


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------- connection
def test_connection_normalises_a_bare_host() -> None:
    """`127.0.0.1:8765` is what people type; it must become a URL."""
    connection = Connection(url="127.0.0.1:8765/")

    assert connection.url == "http://127.0.0.1:8765"
    assert connection.api == "http://127.0.0.1:8765/v1"


def test_connection_prefers_flags_over_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("RAG_STORE_TUI_URL", "http://from-env:1")
    monkeypatch.setenv("RAG_STORE_TUI_TOKEN", "env-token")

    assert Connection.from_env(url="http://flag:2").url == "http://flag:2"
    assert Connection.from_env(token="flag-token").token == "flag-token"
    assert Connection.from_env().url == "http://from-env:1"


def test_connection_ignores_the_gateway_bind_variables(monkeypatch) -> None:
    """`RAG_STORE_GATEWAY_HOST` is a bind address (0.0.0.0 in a container).

    Using it as a connect address would be wrong; the design says so explicitly.
    """
    monkeypatch.setenv("RAG_STORE_GATEWAY_HOST", "0.0.0.0")
    # Deliberately not the default port: if the TUI read this variable at all,
    # using 8765 here would let a broken implementation still look correct.
    monkeypatch.setenv("RAG_STORE_GATEWAY_PORT", "9999")
    monkeypatch.delenv("RAG_STORE_TUI_URL", raising=False)

    assert Connection.from_env().url == ""


# ----------------------------------------------------------------- health
def test_health_merges_v1_health_with_healthz_metadata() -> None:
    fake = FakeGateway()

    async def go():
        async with make_client(fake) as client:
            return await client.health()

    health = run(go())

    assert health.connected is True
    assert health.version == "0.2.0"
    assert health.auth_mode == "dev"
    assert health.bucket_ready is True
    assert health.protocols["rest"].endswith("/v1")
    assert [name for name, _ in health.backends()] == ["vector", "object", "graph"]


def test_health_survives_a_failing_healthz(monkeypatch) -> None:
    """/v1/health already proved reachability; a /healthz gap must not blank the page."""
    fake = FakeGateway()
    fake.healthz = (500, {"detail": "boom"})

    async def go():
        async with make_client(fake) as client:
            return await client.health()

    health = run(go())

    assert health.connected is True
    assert health.version == "0.2.0"      # falls back to /v1/health
    assert health.protocols == {}


def test_health_reports_a_missing_bucket() -> None:
    """The dashboard must be able to see this: it explains a wall of 404s."""
    fake = FakeGateway()
    fake.route("GET /health", 200, {
        "status": "error", "gateway": "rag-store", "version": "0.2.0",
        "auth_mode": "dev", "rest_base": "",
        "vector": {"status": "connected"},
        "object": {"status": "connected", "bucket": "documents", "bucket_ready": False},
        "graph": {"status": "connected"},
    })

    async def go():
        async with make_client(fake) as client:
            return await client.health()

    health = run(go())

    assert health.connected is False
    assert health.bucket_ready is False


# ------------------------------------------------------------ error kinds
@pytest.mark.parametrize("status,error,kind", [
    (401, "invalid_token", "unauthorized"),
    (403, "insufficient_scope", "forbidden"),
    (404, "not_found", "not_found"),
    (413, "payload_too_large", "too_large"),
    (422, "invalid_request", "invalid"),
    (502, "upstream_error", "upstream"),
    (500, "boom", "upstream"),
])
def test_error_bodies_map_to_a_kind(status, error, kind) -> None:
    fake = FakeGateway()
    fake.route("GET /health", status, error_body(error, "msg"))

    async def go():
        async with make_client(fake) as client:
            return await client.health()

    with pytest.raises(GatewayError) as caught:
        run(go())

    assert caught.value.kind == kind
    assert caught.value.status == status
    assert caught.value.error == error


def test_413_carries_the_presign_endpoint() -> None:
    """The screen needs this to redirect a download without parsing a message."""
    fake = FakeGateway()
    fake.route("GET /health", 413, error_body(
        "payload_too_large", "too big",
        {"size": 2_097_152, "max_inline_bytes": 1_048_576,
         "presign_endpoint": "/v1/objects/probe/big.bin/presign"}))

    async def go():
        async with make_client(fake) as client:
            return await client.health()

    with pytest.raises(GatewayError) as caught:
        run(go())

    assert caught.value.kind == "too_large"
    assert caught.value.detail["presign_endpoint"].endswith("/presign")


def test_a_connect_failure_is_offline_not_upstream() -> None:
    """Network failure and a broken backend are different problems."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async def go():
        client = StoreClient(Connection(url="http://127.0.0.1:1", token=""),
                             transport=httpx.MockTransport(refuse))
        try:
            return await client.health()
        finally:
            await client.close()

    with pytest.raises(GatewayError) as caught:
        run(go())

    assert caught.value.kind == "offline"
    assert "无法连接" in caught.value.message


def test_a_non_json_error_body_still_maps_by_status() -> None:
    def plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>bad gateway</html>")

    async def go():
        client = StoreClient(Connection(url="http://127.0.0.1:8765", token=""),
                             transport=httpx.MockTransport(plain))
        try:
            return await client.health()
        finally:
            await client.close()

    with pytest.raises(GatewayError) as caught:
        run(go())

    assert caught.value.kind == "upstream"
    assert caught.value.message  # falls back to the reason phrase


def test_the_token_never_appears_in_an_error_message() -> None:
    """A token in a banner ends up in a screenshot or a bug report."""
    fake = FakeGateway()
    fake.route("GET /health", 401,
               error_body("invalid_token", "Authentication required for t0ken"))

    async def go():
        async with make_client(fake) as client:
            return await client.health()

    with pytest.raises(GatewayError) as caught:
        run(go())

    assert "t0ken" not in caught.value.message
    assert "***" in caught.value.message
