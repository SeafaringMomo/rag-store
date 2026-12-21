"""The database seam: one schema, two backends.

SQLite is exercised by the whole existing suite, since every store is built with
a path. These tests pin the parts that only show up on the other backend:

* the dialect translation — placeholder style, `AUTOINCREMENT`, multi-statement
  scripts — which is what lets one copy of every statement serve both;
* that the stores work end to end on PostgreSQL, including the two behaviours
  that depend on the database rather than the Python: an upsert must update,
  and the conditional `DELETE` must let exactly one caller win.

The PostgreSQL cases need a server and are skipped without one. Point
`RAG_STORE_TEST_PG_URL` at a database to run them; `pgserver` (a pip-installable
embedded PostgreSQL) is used when it is importable, so a checkout can run them
without a deployment.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from rag_store.gateway.access import AccessStore
from rag_store.gateway.ratelimit import build_rate_limiter
from rag_store.gateway.store import OAuthStore
from rag_store.sdk.audit import AuditLog
from rag_store.sdk.database import (DatabaseError, PostgresDatabase,
                                    SQLiteDatabase, as_database, database_for,
                                    safe_identifier)


# ---------------------------------------------------------------- dialect
def test_a_sqlite_schema_is_rewritten_for_postgres() -> None:
    """`INTEGER PRIMARY KEY AUTOINCREMENT` is the one construct with no
    PostgreSQL counterpart; the identity column replaces it."""
    pg = PostgresDatabase("postgresql://ignored/db")

    ddl = pg.ddl("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, x TEXT);")

    assert "GENERATED ALWAYS AS IDENTITY" in ddl
    assert "AUTOINCREMENT" not in ddl


def test_placeholders_are_translated_to_pyformat() -> None:
    from rag_store.sdk.database import _to_pyformat

    assert _to_pyformat("SELECT ? , ?") == "SELECT %s , %s"
    # A literal percent must be escaped for psycopg.
    assert _to_pyformat("SELECT '100%'") == "SELECT '100%%'"


def test_a_schema_name_must_be_a_bare_identifier() -> None:
    """The schema goes into an identifier, which cannot be parameterised."""
    assert safe_identifier("ragstore") == "ragstore"

    with pytest.raises(ValueError, match="valid PostgreSQL identifier"):
        safe_identifier("ragstore; DROP SCHEMA public")


def test_a_new_store_gets_a_sqlite_backend_by_default(tmp_path: Path) -> None:
    backend = database_for(tmp_path / "audit.sqlite3")

    assert isinstance(backend, SQLiteDatabase)


def test_a_url_selects_postgres() -> None:
    backend = database_for(Path("unused"), url="postgresql://h/db")

    assert isinstance(backend, PostgresDatabase)
    assert backend.schema == "ragstore"


def test_a_path_is_still_accepted_by_every_store(tmp_path: Path) -> None:
    """Existing callers pass a path; `as_database` keeps that working."""
    assert isinstance(as_database(tmp_path / "a.sqlite3"), SQLiteDatabase)
    audit = AuditLog(tmp_path / "a.sqlite3")
    audit.record(server="s", tool="t", status="ok", latency_ms=1)
    assert len(audit.recent()) == 1


# ------------------------------------------------------------ PostgreSQL
@pytest.fixture(scope="module")
def pg_url():
    """A PostgreSQL URL, or skip. `pgserver` supplies an embedded one."""
    configured = os.getenv("RAG_STORE_TEST_PG_URL", "")
    if configured:
        yield configured
        return
    try:
        import pgserver  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("no PostgreSQL: set RAG_STORE_TEST_PG_URL or install pgserver")
    import tempfile

    server = pgserver.get_server(tempfile.mkdtemp())
    try:
        yield server.get_uri()
    finally:
        server.cleanup()


@pytest.fixture()
def pg(pg_url):
    """A fresh schema per test.

    A shared schema made these order-dependent: one test's `oauth_clients` row
    satisfied another's `clients == 0`, and a reused `device_code` collided on
    the primary key. The table definitions are the same either way, so an empty
    schema per test is both correct and cheaper to reason about.
    """
    import uuid

    name = f"test_{uuid.uuid4().hex[:12]}"
    backend = PostgresDatabase(pg_url, schema=name)
    yield backend
    if backend._pool is not None:
        backend.close()
    import psycopg

    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


def test_the_audit_trail_round_trips_on_postgres(pg) -> None:
    audit = AuditLog(pg)

    audit.record(server="vector", tool="chunks_search", status="ok",
                 latency_ms=7, subject="alice", detail={"n": 1})

    recent = audit.recent()
    assert [row["tool"] for row in recent] == ["chunks_search"]
    assert recent[0]["subject"] == "alice"
    assert "detail" not in audit.query(limit=1)[0]


def test_an_upsert_updates_rather_than_duplicating_on_postgres(pg) -> None:
    """Both stores rely on `ON CONFLICT ... DO UPDATE`; PostgreSQL evaluates it
    with its own rules, and an unqualified column in the SET is ambiguous."""
    access = AccessStore(pg)
    access.put_user("alice", role="member", display_name="A")
    access.put_user("alice", role="member", display_name="Alice")

    assert len(access.list_users()) == 1
    assert access.get_user("alice").display_name == "Alice"


def test_the_rate_counter_increments_on_postgres(pg) -> None:
    limiter = build_rate_limiter(pg, enabled=True)

    decisions = [limiter.hit("bob", window_secs=60, max_calls=2) for _ in range(3)]

    assert [d.allowed for d in decisions] == [True, True, False]
    assert decisions[-1].used == 3


def test_a_device_code_is_consumed_once_on_postgres(pg) -> None:
    """`take_device` decides the winner by the conditional DELETE's row count."""
    store = OAuthStore(pg)
    store.put_device("dev-1", user_code="AAAA-BBBB", client_id="wb",
                     scopes=["rag:read"], resource="",
                     expires_at=time.time() + 60, interval=0)
    store.approve_device("AAAA-BBBB", "alice")

    assert store.take_device("dev-1") is not None
    assert store.take_device("dev-1") is None


def test_stats_counts_rows_on_postgres(pg) -> None:
    """`SELECT COUNT(*)` is read by column name: PostgreSQL's dict row has no
    positional access, SQLite's has both."""
    store = OAuthStore(pg)

    assert store.stats()["clients"] == 0


def test_a_failed_statement_is_one_error_type(pg) -> None:
    """The stores catch `DatabaseError`, not `psycopg.Error`, so the audit trail
    can log a failed write instead of dying on a backend-specific type."""
    with pytest.raises(DatabaseError):
        with pg.connection() as conn:
            conn.execute("SELECT * FROM table_that_does_not_exist")
