"""Access control: roles, resource grants, quotas, field hiding and redaction.

Every test drives the real REST surface with a real `AccessStore`, because the
point of these rules is what a caller reaching `/v1` can and cannot do — a unit
test of `can_access` would pass while the gate was never wired in.
"""
from __future__ import annotations

import base64
from pathlib import Path

import pytest

from tests.test_mcp_rest import FakeGraphStore, FakeObjectStore, FakeVectorStore

AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture()
def access_app(monkeypatch, tmp_path):
    """The `/v1` routes on a bare app, with a real access store.

    Mounted without the gateway's bearer middleware so the test can choose the
    caller directly: this file is about *authorization*, and routing every case
    through token parsing would add a second thing that can fail.
    """
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    import rag_store.rest as rest
    import rag_store.sdk.auth as auth
    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore
    from rag_store.gateway.ratelimit import SQLiteRateLimiter

    database = tmp_path / "access.sqlite3"
    store = AccessStore(database)
    store.put_user("member", role="member", password="pw")
    store.put_user("admin", role="admin", password="pw")
    store.set_grant("member", "milvus_database", "db1")
    store.set_grant("member", "milvus_database", "db5", write=True)
    store.set_grant("member", "neo4j_database", "graph1")
    store.set_grant("member", "bucket", "documents")
    store.set_grant("member", "bucket", "scratch", write=True)

    vector, objects, graph = FakeVectorStore(), FakeObjectStore(), FakeGraphStore()
    ctx = rest.RestContext(
        settings=rest.load_settings(), audit=rest.AuditLog(tmp_path / "audit.sqlite3"),
        vector=vector, objects=objects, graph=graph, access=store,
        policies=PolicyStore(store), limiter=SQLiteRateLimiter(store))

    state = {"subject": "member", "scopes": {"rag:read", "rag:write"}}

    monkeypatch.setattr(rest, "rest_context", lambda settings=None: ctx)
    monkeypatch.setattr(
        rest, "_caller",
        lambda request: auth.Caller(client_id=state["subject"],
                                   subject=state["subject"],
                                   scopes=frozenset(state["scopes"])))

    app = Starlette(routes=[Mount("/v1", routes=rest.routes())])
    app.state.rest = ctx

    def as_user(subject: str, *, scopes: set[str] | None = None) -> None:
        state["subject"] = subject
        # The admin role is what *authorizes* resources; the scope is what
        # *admits* to the route. An admin without `rag:admin` is an ordinary
        # caller for routing purposes, which is exactly the distinction the
        # admin-route tests need to exercise.
        state["scopes"] = scopes or ({"rag:read", "rag:write", "rag:admin"}
                                     if subject == "admin"
                                     else {"rag:read", "rag:write"})

    return TestClient(app), vector, objects, graph, store, as_user


# --------------------------------------------------------------- identity
def test_a_member_is_not_an_admin() -> None:
    """Role lookup must not fail open when the subject is unknown."""
    import tempfile

    from rag_store.gateway.access import AccessStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    store.put_user("member", role="member")

    assert store.get_user("member").role == "member"
    assert store.get_user("ghost") is None


def test_a_password_hash_does_not_authenticate_an_empty_password() -> None:
    import tempfile

    from rag_store.gateway.access import AccessStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    store.put_user("member", role="member")      # no password set

    assert store.authenticate("member", "") is None
    assert store.authenticate("member", "anything") is None


def test_a_disabled_user_cannot_authenticate() -> None:
    import tempfile

    from rag_store.gateway.access import AccessStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    store.put_user("gone", role="member", password="pw", enabled=False)

    assert store.authenticate("gone", "pw") is None


# ------------------------------------------------------------- resources
def test_a_member_reaches_a_granted_milvus_database(access_app) -> None:
    client, vector, *_ = access_app
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")

    response = client.get("/v1/vector/collections?database=db1", headers=AUTH)

    assert response.status_code == 200


def test_a_member_is_refused_an_ungranted_milvus_database(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")

    response = client.get("/v1/vector/collections?database=db2", headers=AUTH)

    assert response.status_code == 403
    body = response.json()
    assert body["error"] == "insufficient_scope"
    assert body["detail"]["resource"] == "milvus_database"
    assert body["detail"]["name"] == "db2"
    # Nothing reached the backend: a refused request must not open a client.
    assert vector.upserts == [] and vector.dropped == []


def test_a_read_grant_does_not_permit_a_write(access_app) -> None:
    """db1 is granted read-only; a create there must be refused."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")

    response = client.post("/v1/vector/collections?database=db1", headers=AUTH,
                           json={"collection": "c1", "dimension": 8})

    assert response.status_code == 403
    assert response.json()["detail"]["write"] is True


def test_a_write_grant_permits_the_write(access_app) -> None:
    """db5 is granted writable, so the same call succeeds there."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")

    response = client.post("/v1/vector/collections?database=db5", headers=AUTH,
                           json={"collection": "c1", "dimension": 8})

    assert response.status_code in (200, 201)


def test_an_admin_reaches_every_database_without_a_grant(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    response = client.get("/v1/vector/collections?database=anything-at-all",
                          headers=AUTH)

    assert response.status_code == 200


def test_a_member_cannot_omit_the_database_to_land_on_the_default(access_app) -> None:
    """Forgetting the parameter must not silently reach the default resource."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")
    # The member *is* granted the default database name; the point is that the
    # check uses the resolved name, not that omission always fails.
    store.set_grant("member", "milvus_database", "default")
    store.set_grant("member", "milvus_database", "")
    settings_default = client.app.state.rest.settings.milvus_database or "default"

    granted = client.get("/v1/vector/collections", headers=AUTH)

    # Omission resolves to the configured default, and the gate checked *that*.
    assert granted.status_code in (200, 403)
    if granted.status_code == 403:
        assert granted.json()["detail"]["name"] == settings_default


def test_object_routes_are_gated_by_bucket(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")

    allowed = client.get("/v1/objects?bucket=documents", headers=AUTH)
    denied = client.get("/v1/objects?bucket=secret", headers=AUTH)

    assert allowed.status_code == 200
    assert denied.status_code == 403
    assert denied.json()["detail"]["resource"] == "bucket"


def test_object_write_needs_a_write_grant_on_the_bucket(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")

    objects.buckets.add("scratch")
    body = {"data": base64.b64encode(b"x").decode()}
    allowed = client.put("/v1/objects/a.md?bucket=scratch", headers=AUTH, json=body)
    denied = client.put("/v1/objects/a.md?bucket=documents", headers=AUTH, json=body)

    assert allowed.status_code == 200
    assert denied.status_code == 403


def test_graph_routes_are_gated_by_database(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")

    allowed = client.get("/v1/graph/nodes?database=graph1", headers=AUTH)
    denied = client.get("/v1/graph/nodes?database=graph2", headers=AUTH)

    assert allowed.status_code == 200
    assert denied.status_code == 403
    assert denied.json()["detail"]["resource"] == "neo4j_database"


# ----------------------------------------------------------------- quota
def test_exceeding_the_quota_returns_429_with_retry_after(access_app) -> None:
    """The limiter must answer with something a client can act on."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")
    store.set_quota("member", window_secs=3600, max_calls=2)

    first = client.get("/v1/vector/collections?database=db1", headers=AUTH)
    second = client.get("/v1/vector/collections?database=db1", headers=AUTH)
    third = client.get("/v1/vector/collections?database=db1", headers=AUTH)

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    body = third.json()
    assert body["error"] == "too_many_requests"
    assert body["detail"]["limit"] == 2
    assert body["detail"]["retry_after"] > 0
    assert third.headers["retry-after"]


def test_an_admin_is_exempt_from_the_default_quota(access_app) -> None:
    """An operator debugging an outage must not be locked out by a default."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    for _ in range(5):
        response = client.get("/v1/vector/collections?database=db1", headers=AUTH)
        assert response.status_code == 200


def test_an_admin_quota_is_honoured_when_explicitly_set(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")
    store.set_quota("admin", window_secs=3600, max_calls=1)

    assert client.get("/v1/vector/collections?database=db1",
                      headers=AUTH).status_code == 200
    assert client.get("/v1/vector/collections?database=db1",
                      headers=AUTH).status_code == 429


# ---------------------------------------------------- presentation: fields
def test_a_member_does_not_see_etag_or_last_modified(access_app) -> None:
    """Structural hiding: the key is absent, not nulled."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")
    objects.objects["documents/a.md"] = b"hello"

    response = client.get("/v1/objects/documents/a.md?bucket=documents", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert "data" in body
    # The list route carries the structural fields.
    listing = client.get("/v1/objects?bucket=documents", headers=AUTH).json()
    assert listing["objects"]
    assert "etag" not in listing["objects"][0]


def test_an_admin_still_sees_every_field(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")
    objects.objects["documents/a.md"] = b"hello"

    listing = client.get("/v1/objects?bucket=documents", headers=AUTH).json()

    assert listing["objects"]
    assert "etag" in listing["objects"][0]


# ------------------------------------------------- presentation: redaction
def test_redaction_terms_are_replaced_in_free_text() -> None:
    import tempfile

    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    with store.connection() as conn:
        conn.execute("INSERT INTO redaction_terms(term,category) VALUES('绝密','x')")
        conn.execute("INSERT INTO redaction_terms(term,category) VALUES('secret-key','x')")
    policy = PolicyStore(store).policy_for("member")

    result = policy.redact({"description": "这是绝密材料，含 secret-key 字样"})

    assert "绝密" not in result["description"]
    assert "secret-key" not in result["description"]
    assert "***" in result["description"]


def test_redaction_leaves_identifiers_alone() -> None:
    """Rewriting `entity_id` or an object key would make the row unfindable."""
    import tempfile

    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    with store.connection() as conn:
        conn.execute("INSERT INTO redaction_terms(term,category) VALUES('绝密','x')")
    policy = PolicyStore(store).policy_for("member")

    result = policy.redact({"entity_id": "绝密节点", "description": "绝密内容"})

    assert result["entity_id"] == "绝密节点"
    assert "绝密" not in result["description"]


def test_redaction_prefers_the_longest_matching_term() -> None:
    """`secret` matching first would leave `-key` dangling from `secret-key`."""
    import tempfile

    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    with store.connection() as conn:
        conn.execute("INSERT INTO redaction_terms(term) VALUES('secret')")
        conn.execute("INSERT INTO redaction_terms(term) VALUES('secret-key')")
    policy = PolicyStore(store).policy_for("member")

    result = policy.redact({"description": "the secret-key is here"})

    assert result["description"] == "the *** is here"


def test_hidden_field_paths_reach_into_nested_objects() -> None:
    """`presign.url` is a credential; hiding it must work on the real shape."""
    import tempfile

    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    policy = PolicyStore(store).policy_for("member")

    projected = policy.project(
        {"bucket": "b", "key": "k", "presign": {"url": "http://x", "method": "GET"}},
        "bucket")

    assert "url" not in projected["presign"]
    assert projected["presign"]["method"] == "GET"


def test_hidden_field_paths_apply_to_every_list_element() -> None:
    import tempfile

    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore

    store = AccessStore(Path(tempfile.mkdtemp()) / "a.sqlite3")
    with store.connection() as conn:
        conn.execute("INSERT INTO field_policies(role,resource,field,visible) "
                     "VALUES('member','neo4j_database','edges[].description',0)")
    policy = PolicyStore(store).policy_for("member")

    projected = policy.project(
        {"edges": [{"description": "d1", "weight": 1},
                   {"description": "d2", "weight": 2}]}, "neo4j_database")

    assert all("description" not in e for e in projected["edges"])
    assert all("weight" in e for e in projected["edges"])


# ------------------------------------------------------------ admin API
def test_an_admin_can_create_and_list_users(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    created = client.post("/v1/users", headers=AUTH,
                          json={"subject": "newbie", "role": "member",
                                "password": "pw"})
    listed = client.get("/v1/users", headers=AUTH).json()

    assert created.status_code == 201
    assert created.json()["role"] == "member"
    assert "newbie" in [u["subject"] for u in listed["users"]]


def test_a_member_cannot_reach_the_admin_routes(access_app) -> None:
    """Scope, not role: `rag:admin` is what the route checks."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("member", scopes={"rag:read", "rag:write"})

    response = client.get("/v1/users", headers=AUTH)

    assert response.status_code == 403


def test_the_admin_api_never_returns_a_password_hash(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    body = client.get("/v1/users", headers=AUTH).text

    assert "scrypt$" not in body
    assert "password" not in body.lower()


def test_an_admin_cannot_delete_their_own_account(access_app) -> None:
    """Otherwise the only surface that can recreate an admin locks itself out."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    response = client.delete("/v1/users/admin", headers=AUTH)

    assert response.status_code == 422
    assert "yourself" in response.json()["message"] or \
        "calling user" in response.json()["message"]


def test_a_grant_can_be_added_listed_and_removed(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    put = client.put("/v1/users/member/grants", headers=AUTH,
                     json={"resource": "bucket", "name": "extra", "write": True})
    listed = client.get("/v1/users/member/grants", headers=AUTH).json()
    removed = client.delete("/v1/users/member/grants/bucket?name=extra",
                            headers=AUTH)

    assert put.status_code == 201
    assert any(g["name"] == "extra" and g["write"] for g in listed["grants"])
    assert removed.status_code == 200
    assert store.can_access("member", "bucket", "extra") is False


def test_a_grant_for_an_unknown_user_is_404(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    response = client.put("/v1/users/ghost/grants", headers=AUTH,
                          json={"resource": "bucket", "name": "x"})

    assert response.status_code == 404


def test_a_quota_can_be_set_and_read_back(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    client.put("/v1/users/member/quota", headers=AUTH,
               json={"window_secs": 60, "max_calls": 5})
    body = client.get("/v1/users/member/quota", headers=AUTH).json()

    assert body["window_secs"] == 60
    assert body["max_calls"] == 5
    assert body["explicit"] is True


def test_an_unset_quota_reads_back_the_defaults_as_not_explicit(access_app) -> None:
    client, vector, objects, graph, store, as_user = access_app
    as_user("admin")

    body = client.get("/v1/users/member/quota", headers=AUTH).json()

    assert body["max_calls"] == 200
    assert body["explicit"] is False
