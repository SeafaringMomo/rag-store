"""Access control: roles, resource grants, quotas, field hiding and redaction.

Every test drives the real REST surface with a real `AccessStore`, because the
point of these rules is what a caller reaching `/v1` can and cannot do — a unit
test of `can_access` would pass while the gate was never wired in.
"""
from __future__ import annotations

import base64
from pathlib import Path

import pytest

from tests.conftest import FakeGraphStore, FakeObjectStore, FakeVectorStore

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
    # `oauth` explicitly: `_role_of` treats every caller as the owner in `dev`
    # mode (the dev token is the deployment owner), so a fixture that inherited
    # `dev` from the checkout's `.env` would make every member case an admin.
    # This file tests the role/grant model, which only exists in oauth mode.
    import dataclasses

    settings = dataclasses.replace(rest.load_settings(), auth_mode="oauth")
    ctx = rest.RestContext(
        settings=settings, audit=rest.AuditLog(tmp_path / "audit.sqlite3"),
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


def test_the_dev_token_is_the_owner_in_dev_mode(monkeypatch, tmp_path) -> None:
    """`dev` mode hands out one token and calls it the deployment owner.

    Its subject is not a row in `users`, so resolving the role like any other
    caller made it a `member`; a member needs a grant for every database and
    bucket, so with the access store present the dev token could read **no**
    backend. That broke the documented bootstrap — the dev token is how the
    first admin and member accounts get created.
    """
    import dataclasses
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    import rag_store.rest as rest
    import rag_store.sdk.auth as auth
    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore
    from rag_store.gateway.ratelimit import SQLiteRateLimiter
    from tests.conftest import (FakeGraphStore, FakeObjectStore, FakeVectorStore,
                                     settings_for)

    store = AccessStore(tmp_path / "access.sqlite3")
    # A user row exists, but none for the dev subject: that is the situation
    # that used to demote the dev token to member.
    store.put_user("someone", role="member", password="pw")
    settings = dataclasses.replace(settings_for(tmp_path), auth_mode="dev")
    ctx = rest.RestContext(
        settings=settings, audit=rest.AuditLog(tmp_path / "audit.sqlite3"),
        vector=FakeVectorStore(), objects=FakeObjectStore(), graph=FakeGraphStore(),
        access=store, policies=PolicyStore(store),
        limiter=SQLiteRateLimiter(store))
    monkeypatch.setattr(rest, "rest_context", lambda s=None: ctx)
    # Same identity `StaticTokenVerifier` produces: subject == its client_id.
    monkeypatch.setattr(rest, "_caller", lambda request: auth.Caller(
        client_id="dev", subject="dev", scopes=frozenset({"rag:read", "rag:write",
                                                          "rag:admin"})))
    app = Starlette(routes=[Mount("/v1", routes=rest.routes())])
    app.state.rest = ctx
    client = TestClient(app)

    for path in ("/v1/vector/collections?database=apptest_database",
                 "/v1/objects", "/v1/graph/nodes", "/v1/users"):
        response = client.get(path, headers=AUTH)
        assert response.status_code == 200, (path, response.text)

    # And it can create the first account, which is the whole point.
    created = client.post("/v1/users", headers=AUTH,
                          json={"subject": "first", "role": "admin", "password": "pw"})
    assert created.status_code == 201
    assert store.get_user("first").role == "admin"


def test_a_member_cannot_omit_the_database_to_land_on_the_default(access_app) -> None:
    """Forgetting the parameter must not silently reach the default resource."""
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")
    # The member *is* granted the default database name; the point is that the
    # check uses the resolved name, not that omission always fails.
    store.set_grant("member", "milvus_database", "default")
    store.set_grant("member", "milvus_database", "")
    from rag_store.sdk.settings import normalize_milvus_database

    # The gate resolves the default in its Milvus spelling, so compare with
    # that, not with the raw configured string.
    settings_default = (normalize_milvus_database(
        client.app.state.rest.settings.milvus_database) or "default")

    granted = client.get("/v1/vector/collections", headers=AUTH)

    # Omission resolves to the configured default, and the gate checked *that*.
    # A granted default is allowed through; an ungranted one is a 400 that names
    # the default it resolved to, so the caller is told to pass the parameter
    # rather than sent looking for a grant that is not the problem.
    assert granted.status_code in (200, 400)
    if granted.status_code == 400:
        assert granted.json()["detail"]["default"] == settings_default


def test_a_default_database_grant_uses_the_name_milvus_actually_opens(
        access_app) -> None:
    """A configured name with a hyphen must be checked in its Milvus spelling.

    `MILVUS_DATABASE=apptest-database` is created and queried as
    `apptest_database` (Milvus allows only letters, digits and `_`). The grant
    check used the raw configured string, so a grant for the Milvus spelling
    could never satisfy it: a member was refused the gateway's own default
    database (`403 ... milvus_database 'apptest-database'`) while the backend
    was reading `apptest_database`.
    """
    import dataclasses

    client, vector, objects, graph, store, as_user = access_app
    ctx = client.app.state.rest
    ctx.settings = dataclasses.replace(ctx.settings, milvus_database="apptest-database")
    as_user("member")
    # Grant the name the *backend* opens, not the configured spelling.
    store.set_grant("member", "milvus_database", "apptest_database")

    response = client.get("/v1/vector/collections", headers=AUTH)

    assert response.status_code == 200
    assert vector.upserts == [] and vector.dropped == []


def test_an_explicit_database_is_normalized_before_the_grant_check(
        access_app) -> None:
    """`?database=apptest-database` must be checked as `apptest_database`.

    Otherwise the grant is matched under one spelling while Milvus opens the
    other: the request is refused even though the grant names the database the
    gateway actually reads. The same value must also reach the store unchanged,
    or a grant check could pass and the client still open the wrong database.
    """
    client, vector, objects, graph, store, as_user = access_app
    as_user("member")
    store.set_grant("member", "milvus_database", "apptest_database")

    response = client.get(
        "/v1/vector/collections?database=apptest-database", headers=AUTH)

    assert response.status_code == 200
    # The store was opened with the normalized name, not the raw query value.
    assert vector.last_database == "apptest_database"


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


# ------------------------------------------------------- OAuth consent identity
def _oauth_provider(tmp_path, *, with_user: bool = True):
    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.oauth_provider import SimpleOAuthProvider
    from rag_store.gateway.store import OAuthStore

    access = AccessStore(tmp_path / "access.sqlite3")
    if with_user:
        access.put_user("alice", role="member", password="alice-pw")
        access.put_user("boss", role="admin", password="boss-pw")
    return SimpleOAuthProvider(
        OAuthStore(tmp_path / "oauth.sqlite3"), admin_password="s3cret",
        access_ttl=3600, refresh_ttl=3600, access_store=access), access


def test_consent_authenticates_a_real_user_and_carries_its_subject(tmp_path) -> None:
    """The token's subject was hard-coded to "operator", so every caller was
    the same principal and the role model could never apply over OAuth."""
    provider, access = _oauth_provider(tmp_path)
    request_id = _make_pending(provider)

    from urllib.parse import parse_qs, urlparse

    redirect = provider.approve(request_id, "alice-pw", "alice")
    code = parse_qs(urlparse(redirect).query)["code"][0]

    # `peek_code` rather than `take_code`: the exchange consumes it later.
    assert provider.store.peek_code(code).subject == "alice"


def test_an_admin_approval_carries_the_admin_subject(tmp_path) -> None:
    """The subject is what `_role_of` resolves, so an admin token must say so."""
    provider, access = _oauth_provider(tmp_path)
    request_id = _make_pending(provider)

    from urllib.parse import parse_qs, urlparse

    redirect = provider.approve(request_id, "boss-pw", "boss")
    code = parse_qs(urlparse(redirect).query)["code"][0]

    assert provider.store.peek_code(code).subject == "boss"
    assert access.get_user("boss").role == "admin"


def test_a_wrong_password_does_not_consume_the_pending_request(tmp_path) -> None:
    """The consent page re-renders on failure, so the request must survive."""
    provider, access = _oauth_provider(tmp_path)
    request_id = _make_pending(provider)

    import pytest as _pytest

    with _pytest.raises(PermissionError):
        provider.approve(request_id, "wrong", "alice")

    assert provider.pending(request_id) is not None


def test_an_unknown_user_and_a_bad_password_are_indistinguishable(tmp_path) -> None:
    """Otherwise the consent page becomes a username enumeration oracle."""
    provider, access = _oauth_provider(tmp_path)
    first = _make_pending(provider, client_id="c1")
    second = _make_pending(provider, client_id="c2")

    import pytest as _pytest

    with _pytest.raises(PermissionError) as unknown:
        provider.approve(first, "whatever", "ghost")
    with _pytest.raises(PermissionError) as wrong:
        provider.approve(second, "whatever", "alice")

    assert str(unknown.value) == str(wrong.value)


def test_the_admin_password_still_works_before_any_user_exists(tmp_path) -> None:
    """Bootstrap: the first token cannot require a token to create its user."""
    provider, access = _oauth_provider(tmp_path, with_user=False)
    request_id = _make_pending(provider)

    from urllib.parse import parse_qs, urlparse

    redirect = provider.approve(request_id, "s3cret", "")

    assert "code=" in redirect


def test_a_disabled_user_cannot_approve(tmp_path) -> None:
    provider, access = _oauth_provider(tmp_path)
    access.put_user("alice", role="member", password="alice-pw", enabled=False)
    request_id = _make_pending(provider)

    import pytest as _pytest

    with _pytest.raises(PermissionError):
        provider.approve(request_id, "alice-pw", "alice")


def _make_pending(provider, *, client_id: str = "c1") -> str:
    """Put one authorization request into the pending store, as `/authorize` would."""
    from mcp.shared.auth import OAuthClientInformationFull

    client = OAuthClientInformationFull(
        client_id=client_id, client_secret="s",
        redirect_uris=["http://localhost/cb"], client_name="probe")
    provider.store.put_client(client)
    request_id = "req-" + client_id
    provider.store.put_pending(request_id, client_id, {
        "scopes": ["rag:read"], "code_challenge": "abc",
        "redirect_uri": "http://localhost/cb", "state": "xyz",
        "redirect_uri_provided_explicitly": True, "resource": None})
    return request_id


# --------------------------------------------------- OAuth client seeding
def _client_app(monkeypatch, tmp_path, *, auth_mode: str = "oauth", scopes=None):
    """The `/v1` routes with a chosen auth mode and a real OAuth store."""
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    import rag_store.rest as rest
    import rag_store.sdk.auth as auth
    from rag_store.gateway.access import AccessStore
    from rag_store.gateway.presentation import PolicyStore
    from tests.conftest import settings_for

    settings = settings_for(tmp_path, auth_mode=auth_mode)
    store = AccessStore(tmp_path / "access.sqlite3")
    store.put_user("admin", role="admin")
    ctx = rest.RestContext(
        settings=settings, audit=rest.AuditLog(tmp_path / "audit.sqlite3"),
        vector=FakeVectorStore(), objects=FakeObjectStore(), graph=FakeGraphStore(),
        access=store, policies=PolicyStore(store))

    granted = scopes or {"rag:read", "rag:write", "rag:admin"}
    monkeypatch.setattr(rest, "rest_context", lambda s=None: ctx)
    monkeypatch.setattr(rest, "_caller", lambda request: auth.Caller(
        client_id="admin", subject="admin", scopes=frozenset(granted)))

    app = Starlette(routes=[Mount("/v1", routes=rest.routes())])
    app.state.rest = ctx
    return TestClient(app)


def test_seeding_a_client_pins_its_scopes_and_redirects(monkeypatch, tmp_path) -> None:
    client = _client_app(monkeypatch, tmp_path)

    response = client.put("/v1/oauth/clients", json={
        "client_id": "workbench", "client_name": "RAG 工作台",
        "redirect_uris": ["http://127.0.0.1:8765/callback"],
        "scopes": ["rag:read", "rag:write"]})
    listed = client.get("/v1/oauth/clients").json()

    assert response.status_code == 201
    assert listed["count"] == 1
    assert listed["clients"][0]["client_id"] == "workbench"
    assert listed["clients"][0]["scopes"] == ["rag:read", "rag:write"]


def test_a_client_scope_outside_the_allowed_set_is_rejected(monkeypatch, tmp_path) -> None:
    """A seeded client's scope is its ceiling; a typo must not become a grant."""
    client = _client_app(monkeypatch, tmp_path)

    response = client.put("/v1/oauth/clients", json={
        "client_id": "bad", "redirect_uris": ["http://localhost/cb"],
        "scopes": ["rag:read", "rag:everything"]})

    assert response.status_code == 422
    assert client.get("/v1/oauth/clients").json()["count"] == 0


def test_client_routes_are_admin_only(monkeypatch, tmp_path) -> None:
    client = _client_app(monkeypatch, tmp_path, scopes={"rag:read"})
    assert client.get("/v1/oauth/clients").status_code == 403


def test_client_routes_refuse_in_dev_mode(monkeypatch, tmp_path) -> None:
    """Clients are an OAuth concept; in dev mode there is nobody to register."""
    client = _client_app(monkeypatch, tmp_path, auth_mode="dev")

    response = client.put("/v1/oauth/clients", json={
        "client_id": "x", "redirect_uris": ["http://localhost/cb"],
        "scopes": ["rag:read"]})

    assert response.status_code == 409


def test_deleting_a_client_removes_it_and_a_missing_one_is_404(monkeypatch,
                                                              tmp_path) -> None:
    client = _client_app(monkeypatch, tmp_path)
    client.put("/v1/oauth/clients", json={
        "client_id": "gone", "redirect_uris": ["http://localhost/cb"],
        "scopes": ["rag:read"]})

    assert client.delete("/v1/oauth/clients/gone").status_code == 200
    assert client.get("/v1/oauth/clients").json()["count"] == 0
    assert client.delete("/v1/oauth/clients/gone").status_code == 404


# --------------------------------------- permission-matrix round: two defects
def test_me_returns_grants_for_a_member_that_has_them(access_app) -> None:
    """`/v1/me` was a 422 for every member holding a grant.

    The handler built `GrantOut` instances and handed them to `CallerIdentity`,
    whose list field re-validates its items from their `dict` form — which a
    nested model does not satisfy. An admin has no grants, so the bug was
    invisible from the account most testing used.
    """
    client, _vector, _objects, _graph, store, as_user = access_app
    # A subject of its own: the fixture's store is shared with the other tests
    # in this file, several of which grant things to "member".
    store.put_user("granted_member", role="member")
    store.set_grant("granted_member", "milvus_database", "perm_alpha", write=True)
    as_user("granted_member")

    response = client.get("/v1/me", headers=AUTH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["role"] == "member"
    assert body["grants"] == [{"resource": "milvus_database",
                               "name": "perm_alpha", "write": True}]


def test_omitting_an_ungranted_database_is_400_not_403(access_app) -> None:
    """A member who names nothing must be told to name something.

    403 says "that resource is not yours", which sends the caller to look for a
    grant. When the resource was never named, the answer is 400: the default is
    simply not granted, and any name they do hold would have worked.
    """
    client, *_ = access_app
    _client, _vector, _objects, _graph, store, as_user = access_app
    as_user("member")

    response = client.get("/v1/vector/collections", headers=AUTH)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert "database=" in response.json()["message"]


# ---------------------------------------------------- permission-matrix: presign
def test_a_member_does_not_receive_a_presigned_url(access_app) -> None:
    """`presign.url` is a credential, and it is a *top-level* field.

    The hide rule was written as `presign.url`, but the response is
    `{bucket, key, url, method, expires_in}` — nothing is nested under
    `presign`, so the rule matched nothing and every member received a working
    direct-download URL, bypassing the inline ceiling and every field policy.
    """
    client, _vector, objects, _graph, _store, as_user = access_app
    as_user("member")
    objects.objects["a.pdf"] = b"big"

    # `scratch` is the fixture's bucket with a write grant; presign is a POST,
    # so a read-only grant is refused before the response is built.
    response = client.post("/v1/objects/a.pdf/presign?bucket=scratch",
                           headers=AUTH, json={"method": "GET"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert "url" not in body
    assert body["method"] == "GET"


def test_an_admin_still_receives_a_presigned_url(access_app) -> None:
    client, _vector, objects, _graph, _store, as_user = access_app
    as_user("admin")
    objects.objects["a.pdf"] = b"big"

    body = client.post("/v1/objects/a.pdf/presign?bucket=scratch",
                       headers=AUTH, json={"method": "GET"}).json()

    assert body["url"]


# --------------------------------------------------- permission-matrix: disabled
def test_a_disabled_account_cannot_keep_using_its_token(access_app) -> None:
    """Disabling stopped the *next* login, not the token already issued.

    `_role_of` demoted a disabled subject to member, and a member with a grant
    kept reading — so the one action taken because a token leaked left the
    leaked token working until it expired. A token outliving its account is the
    normal case, so the check runs on every request.
    """
    client, _vector, objects, _graph, store, as_user = access_app
    store.put_user("frozen", role="member", password="pw")
    store.set_grant("frozen", "bucket", "documents", write=True)
    as_user("frozen")

    # Live before the disable.
    assert client.get("/v1/objects?bucket=documents", headers=AUTH).status_code == 200

    store.put_user("frozen", role="member", password="pw", enabled=False)

    refused = client.get("/v1/objects?bucket=documents", headers=AUTH)
    assert refused.status_code == 403
    assert refused.json()["detail"]["enabled"] is False


def test_me_still_answers_for_a_disabled_account(access_app) -> None:
    """A disabled caller must be able to learn *why* every request now fails."""
    client, _vector, _objects, _graph, store, as_user = access_app
    store.put_user("frozen2", role="member", password="pw", enabled=False)
    as_user("frozen2")

    response = client.get("/v1/me", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["enabled"] is False


def test_me_reports_a_deleted_account_as_disabled(access_app) -> None:
    """A deleted subject has no row, and must not read as `enabled: true`.

    `enabled` was `user is None or user.enabled`, so a token whose account had
    been deleted got `enabled: true` from `/v1/me` while every other route
    refused it with `detail.enabled: false` — the one route a client consults
    to explain a 403 told it the opposite.
    """
    client, _vector, _objects, _graph, store, as_user = access_app
    store.put_user("gone_user", role="member", password="pw")
    store.delete_user("gone_user")
    as_user("gone_user")

    response = client.get("/v1/me", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["enabled"] is False
