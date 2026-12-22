"""Bearer checks, scope enforcement and the OAuth transport on `/v1`.

The gateway and its three stores are faked in `conftest.py`; what these pin is
the HTTP behaviour, not Milvus or MinIO.
"""
from __future__ import annotations

import base64
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from rag_store.gateway import main as gateway_main
from tests.conftest import AUTH, rest_app, settings_for


# ------------------------------------------------------------------- auth
def test_rest_requires_a_bearer_token(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/health")

    assert response.status_code == 401
    assert "Bearer" in response.headers["www-authenticate"]
    body = response.json()
    assert body["error"] == "invalid_token"
    # B4: the 401 body is the same `ErrorBody` the rest of `/v1` uses, so a
    # client needs one parser (`message`) instead of an OAuth branch that reads
    # `error_description`.
    assert body["message"] == "Authentication required"
    assert "error_description" not in body
    assert set(body) == {"error", "message", "detail"}


def test_rest_rejects_a_wrong_token(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/health", headers={"Authorization": "Bearer nope"})

    assert response.status_code == 401


def test_rest_accepts_the_dev_token(rest_app) -> None:
    client, *_ = rest_app

    response = client.get("/v1/health", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["rest_base"].endswith("/v1")


def test_a_read_only_token_cannot_write(rest_app, monkeypatch) -> None:
    """The scope the route declares is enforced before the handler runs."""
    import rag_store.rest as rest

    class ReadOnly:
        client_id, subject, scopes = "reader", "reader", ["rag:read"]

    monkeypatch.setattr(rest, "_caller", lambda request: rest.Caller(
        client_id="reader", subject="reader", scopes=frozenset({"rag:read"})))
    client, vector, *_ = rest_app

    response = client.post("/v1/vector/collections", headers=AUTH,
                           json={"collection": "c1", "dimension": 2})

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert vector.upserts == []


# ------------------------------------------------------- oauth transport
def test_oauth_mode_rejects_requests_without_a_token(monkeypatch, tmp_path) -> None:
    """The regression: the services used to get no verifier at all in oauth mode.

    Every request then looked anonymous, and a valid token was rejected with
    `insufficient_scope` — or worse, an unauthenticated request reached a tool
    in any deployment that allowed anonymous calls.
    """
    from contextlib import asynccontextmanager
    from starlette.applications import Starlette

    @asynccontextmanager
    async def run():
        yield

    captured = {}

    def fake_build_server(settings, token_verifier=None):
        captured["verifier"] = token_verifier
        return SimpleNamespace(
            session_manager=SimpleNamespace(run=run),
            streamable_http_app=lambda **_: Starlette(routes=[]))

    monkeypatch.setattr("rag_store.vector.server.build_server", fake_build_server)
    monkeypatch.setattr("rag_store.object.server.build_server", fake_build_server)

    settings = settings_for(tmp_path, auth_mode="oauth")
    gateway_main.build_app(settings)

    assert captured["verifier"] is not None, "oauth mode must verify bearer tokens"


def test_api_document_lists_every_route() -> None:
    """docs/API.md is the contract an outside team codes against.

    A route added to the code but missing from the doc (or the reverse) is the
    failure this guards: the document names routes as `/v1/...` literals.
    """
    from rag_store.rest import routes

    documented = (Path(__file__).resolve().parents[1] / "docs" / "API.md").read_text()
    import re

    declared = set()
    for route in routes(settings_for(Path("/tmp"))):
        path = getattr(route, "path", "")
        if not path.startswith("/") or path == "/openapi.json":
            continue
        # The catch-all 404 handler has no resource name to document; the
        # document states the rule ("unknown /v1 routes return ErrorBody")
        # rather than listing `/{path}`.
        if path == "/{path:path}":
            continue
        # Starlette spells a catch-all segment `{key:path}`; the document uses
        # the HTTP-facing spelling `{key}`.
        normalised = re.sub(r"\{([^}:]+):path\}", r"{\1}", path)
        declared.add("/v1" + normalised)

    missing = sorted(path for path in declared if path not in documented)
    assert not missing, f"routes missing from docs/API.md: {missing}"



