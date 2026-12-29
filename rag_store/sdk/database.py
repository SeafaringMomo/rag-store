"""Where the gateway keeps its own state: audit trail, users, grants, tokens.

`AuditLog`, `AccessStore` and `OAuthStore` share this module and were all
written against SQLite. A single-file database cannot be shared by replicas, so
the same schema has to be able to live in a server. This module is the seam, and
only the seam: the stores still write plain SQL, and the dialect is chosen once,
here.

Two dialects are supported, selected by `RAG_STORE_DATABASE_URL`:

* unset — SQLite, a file under the data directory. The unchanged default: a
  single-container deployment needs no second service.
* a libpq URL (`postgresql://user:pass@host:5432/db`) — PostgreSQL. Every store
  shares one schema, named by `RAG_STORE_DB_SCHEMA` (default `ragstore`), so
  several gateways can share one server without colliding with each other.

The stores keep SQLite's `?` placeholder because that is what they were written
with; the PostgreSQL connection rewrites it to `%s` as the statement is handed
over. One copy of every statement survives, and no call site changes: both
backends yield an object with `execute(sql, params)`, and rows support
`row["column"]`.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Protocol

logger = logging.getLogger(__name__)


class DatabaseError(Exception):
    """A storage failure the caller may log and continue past.

    Both backends surface failures as this, so a store catches one type instead
    of `sqlite3.Error` in one deployment and `psycopg.Error` in another.
    """


class Database(Protocol):
    """What a store needs: a transaction scope over a connection-like object."""

    def connection(self) -> Iterator[Any]:
        """Yield a connection with `execute()`, `commit()`, `rollback()`."""

    def ddl(self, script: str) -> str:
        """Adapt a SQLite-shaped schema script to this dialect."""


# --------------------------------------------------------------------- SQLite
class SQLiteDatabase:
    """A file, opened per transaction — the pre-existing behaviour, unchanged."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def ddl(self, script: str) -> str:
        return script


# ----------------------------------------------------------------- PostgreSQL
#: `?` is SQLite's placeholder; psycopg takes `%s`, and a literal `%` in the
#: statement has to be doubled. No statement in this package contains a literal
#: `%`, so escaping first is safe and keeps the substitution order right.
_PLACEHOLDER = re.compile(r"\?")


def _to_pyformat(sql: str) -> str:
    return _PLACEHOLDER.sub("%s", sql.replace("%", "%%"))


#: `INTEGER PRIMARY KEY AUTOINCREMENT` has no PostgreSQL counterpart. An
#: identity column replaces it and behaves the same for the only thing the
#: stores use it for: an ever-increasing id.
_AUTOINCREMENT = re.compile(
    r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.IGNORECASE)


#: SQLite's `REAL` is a double. PostgreSQL's `REAL` is float4, which holds only
#: ~7 significant digits: a Unix timestamp near 1.8e9 is rounded to a multiple
#: of 128, so an `expires_at` written as "now + 60" could read back as already
#: expired and a device code or token would be rejected the moment it was
#: issued. The SQLite schema is translated to `DOUBLE PRECISION`, which is the
#: same type SQLite was actually storing.
_REAL = re.compile(r"\bREAL\b", re.IGNORECASE)


def _postgres_ddl(script: str) -> str:
    script = _AUTOINCREMENT.sub(
        "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY", script)
    return _REAL.sub("DOUBLE PRECISION", script)


class _PostgresConnection:
    """`execute(sql, params)` over psycopg, translating SQLite placeholders.

    This is what keeps every store's SQL byte-identical across the two
    backends. It also makes statement failures raise `DatabaseError`, so the
    stores' existing "audit must not break a call" handling keeps working.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: tuple | list = ()) -> Any:
        try:
            return self._conn.execute(_to_pyformat(sql), params)
        except Exception as exc:  # noqa: BLE001 - one error type for both backends
            raise DatabaseError(str(exc)) from exc

    def executescript(self, script: str) -> None:
        for statement in _statements(script):
            self.execute(statement)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()


def _statements(script: str) -> list[str]:
    """Split a `CREATE TABLE ...; CREATE INDEX ...;` script into statements.

    psycopg refuses multiple statements in one `execute`, and the schema
    constants are written as one block because SQLite's `executescript` takes
    them that way. Splitting on `;` is sufficient here: these scripts contain
    no `;` inside a literal or a function body.
    """
    return [part.strip() for part in script.split(";") if part.strip()]


class PostgresDatabase:
    """A libpq URL. All stores share one schema.

    The schema is created on first use; every pooled connection is pinned to it
    through `search_path`, so the statements in the stores stay unqualified and
    match the SQLite ones exactly. A pool is used because each request opens a
    connection, and a fresh TCP + auth round trip per audit row would cost more
    than the write.
    """

    def __init__(self, url: str, schema: str = "ragstore") -> None:
        self.url = url
        self.schema = safe_identifier(schema)
        self._pool = None

    def _ensure_schema(self) -> None:
        from psycopg import sql

        with self._raw_connect() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}")
                         .format(sql.Identifier(self.schema)))
            conn.commit()

    def _raw_connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.url, row_factory=dict_row,
                               options=f"-c search_path={self.schema}",
                               connect_timeout=5)

    def _acquire_pool(self):
        if self._pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            self._pool = ConnectionPool(
                self.url, min_size=1, max_size=8, open=True,
                kwargs={"row_factory": dict_row,
                        "options": f"-c search_path={self.schema}",
                        "connect_timeout": 5})
            self._ensure_schema()
            logger.info("postgres pool ready schema=%s", self.schema)
        return self._pool

    @contextmanager
    def connection(self) -> Iterator[_PostgresConnection]:
        pool = self._acquire_pool()
        try:
            with pool.connection() as conn:
                wrapped = _PostgresConnection(conn)
                yield wrapped
                conn.commit()
        except DatabaseError:
            raise
        except Exception as exc:  # noqa: BLE001 - auth, network, pool timeout
            raise DatabaseError(str(exc)) from exc

    def ddl(self, script: str) -> str:
        return _postgres_ddl(script)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None


_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def safe_identifier(name: str) -> str:
    """A schema name goes into an identifier, which cannot be parameterised.

    Restricted to what PostgreSQL accepts unquoted, so a configuration value
    cannot smuggle in a second statement.
    """
    value = (name or "").strip()
    if not _IDENTIFIER.match(value):
        raise ValueError(
            f"RAG_STORE_DB_SCHEMA={name!r} is not a valid PostgreSQL identifier "
            "(letters, digits, underscore; must not start with a digit)")
    return value


#: One `PostgresDatabase` per `(url, schema)`, keyed here so every store that
#: asks for the same backend shares one connection pool.
#:
#: `database_for` used to build a fresh handle on every call, and each handle
#: opens its own pool (min 1, max 8). One `rest_context` therefore held two
#: pools for the same database, and `/v1/oauth/clients` built a third *per
#: request*. The pools were reclaimed only when the handle was garbage
#: collected, so the live connection count drifted with traffic instead of
#: staying at what one pool allowed.
#:
#: The key includes the schema because two schemas in one database are two
#: isolated sets of tables that must not share a `search_path`.
_BACKENDS: dict[tuple[str, str], "PostgresDatabase"] = {}


def reset_backends() -> None:
    """Close and forget every shared backend.

    For tests and for a process that re-reads settings: it keeps one suite's
    pool out of the next, and lets a changed URL take effect. Nothing in the
    running gateway calls it — a gateway keeps its pool for its lifetime.
    """
    for backend in list(_BACKENDS.values()):
        backend.close()
    _BACKENDS.clear()


def database_for(path: Path | str, *, url: str = "",
                 schema: str = "ragstore") -> Any:
    """PostgreSQL when a URL is configured, else SQLite at `path`.

    With a URL the handle is shared per `(url, schema)`: PostgreSQL's pool is
    the thing worth keeping, and every store in the process talks to the same
    schema. SQLite stays per-path — the file is cheap to open and a shared
    connection would serialise unrelated callers.
    """
    if url:
        key = (url, schema)
        backend = _BACKENDS.get(key)
        if backend is None:
            backend = PostgresDatabase(url, schema)
            _BACKENDS[key] = backend
        return backend
    return SQLiteDatabase(path)


def as_database(value: Any, *, default_path: Path | str | None = None) -> Any:
    """Accept a `Database` or a path; every existing caller passes a path."""
    if value is None:
        if default_path is None:
            return None
        return SQLiteDatabase(default_path)
    if isinstance(value, (str, Path)):
        return SQLiteDatabase(value)
    return value
