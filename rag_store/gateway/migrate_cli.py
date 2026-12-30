"""Move the gateway's state from SQLite files into PostgreSQL.

`rag_store.sdk.database` selects a backend but does not convert data, and a
deployment that has been running on SQLite has real audit rows, accounts and
refresh tokens. This command copies them once, in one transaction, and says
what it moved.

    rag-store-migrate --url postgresql://rag:pw@host:5432/ragstore --dry-run
    rag-store-migrate --url postgresql://rag:pw@host:5432/ragstore

What it reads: the three SQLite files the gateway writes —
`RAG_STORE_AUDIT_DATABASE`, and `access.sqlite3` / `oauth.sqlite3` beside it.
What it writes: the same schema in the target PostgreSQL database, under
`RAG_STORE_DB_SCHEMA`. The SQLite files are never modified.

Design notes
------------
* **The schema comes from the store modules**, not from a copy here. A second
  hand-maintained list is a migration that silently drops a column the code
  later added.
* **Ids are preserved.** The audit log's `id` is what `/v1/audit` pages by and
  `redaction_terms.id` is what an operator's notes refer to, so they are
  inserted explicitly (`OVERRIDING SYSTEM VALUE`) and the identity sequence is
  advanced past the highest one. Without that the first new row collides.
* **One transaction.** A half-copied audit trail is worse than none: the
  operator cannot tell which calls are missing. A failure rolls the whole
  target back.
* **A non-empty target is refused** unless `--replace` is given, which drops
  the schema first. Migrating into tables that already hold rows would either
  fail on a primary key halfway through or silently double-count the audit
  trail.
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from rag_store.gateway.access import _SCHEMA as ACCESS_SCHEMA
from rag_store.gateway.store import _SCHEMA as OAUTH_SCHEMA
from rag_store.sdk.audit import _SCHEMA as AUDIT_SCHEMA
from rag_store.sdk.database import safe_identifier
from rag_store.sdk.settings import Settings, load_settings

logger = logging.getLogger(__name__)

#: (source file suffix, schema, tables in dependency order). Order matters only
#: for readability: no table here has a foreign key.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("audit.sqlite3", AUDIT_SCHEMA, ("audit_log",)),
    ("access.sqlite3", ACCESS_SCHEMA,
     ("users", "grants", "quotas", "field_policies", "redaction_terms",
      "usage_windows")),
    ("oauth.sqlite3", OAUTH_SCHEMA,
     ("oauth_clients", "oauth_pending", "oauth_codes", "oauth_access_tokens",
      "oauth_refresh_tokens", "oauth_devices")),
)

#: Tables whose primary key is an identity column. The migration inserts the
#: original ids and then advances the sequence.
IDENTITY_TABLES: dict[str, str] = {"audit_log": "id", "redaction_terms": "id"}


@dataclass
class Plan:
    """What a migration would do, computed before anything is written."""

    tables: dict[str, int] = field(default_factory=dict)
    missing_files: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.tables.values())


def _sqlite_rows(path: Path, table: str, columns: list[str]) -> Iterator[tuple]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        query = f"SELECT {', '.join(columns)} FROM {table}"
        for row in conn.execute(query):
            yield tuple(row)
    finally:
        conn.close()


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def read_plan(settings: Settings) -> Plan:
    """Count what each source file holds, and note any that do not exist."""
    plan = Plan()
    base = settings.audit_database.parent
    for suffix, _schema, tables in SOURCES:
        path = base / suffix
        if not path.is_file():
            plan.missing_files.append(str(path))
            continue
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            names = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table in tables:
                if table in names:
                    plan.tables[table] = conn.execute(
                        f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()
    return plan


def _target_counts(conn: Any, schema: str) -> dict[str, int]:
    """Row counts per table, or 0 where the table does not exist yet.

    The absence of a table is expected (a fresh schema); anything else is not,
    so only `UndefinedTable` is swallowed. Catching every exception here hid a
    real bug: the connection used tuple rows, `row["n"]` raised TypeError, and
    the migration concluded the target was empty and re-inserted everything.
    """
    import psycopg

    counts: dict[str, int] = {}
    for _suffix, _schema, tables in SOURCES:
        for table in tables:
            try:
                row = conn.execute(
                    f'SELECT COUNT(*) AS n FROM "{schema}"."{table}"').fetchone()
                counts[table] = int(row["n"])
            except psycopg.errors.UndefinedTable:
                conn.rollback()
                counts[table] = 0
    return counts


def migrate(settings: Settings, *, url: str, schema: str,
            replace: bool = False) -> dict[str, int]:
    """Copy every source table into PostgreSQL. Returns rows written per table."""
    import psycopg
    from psycopg import sql

    schema = safe_identifier(schema)
    base = settings.audit_database.parent
    plan = read_plan(settings)
    if plan.total == 0:
        raise SystemExit("nothing to migrate: no SQLite files or no rows in them")

    written: dict[str, int] = {}
    from psycopg.rows import dict_row

    # Rows are read by column name, the same way the gateway's own connection
    # wrapper does it; a tuple row would make `_target_counts` fail silently.
    with psycopg.connect(url, autocommit=False, row_factory=dict_row) as conn:
        # The schema's tables are created through the same seam the gateway
        # uses, so a column added to a store module is created here too. The
        # schema itself must exist first: a failed CREATE TABLE aborts the whole
        # transaction, and every later statement then fails as "transaction is
        # aborted" without naming the real problem.
        from rag_store.sdk.database import PostgresDatabase

        backend = PostgresDatabase(url, schema)
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}")
                     .format(sql.Identifier(schema)))
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        _create_tables(conn, backend)
        conn.commit()

        present = _target_counts(conn, schema)
        occupied = {table: n for table, n in present.items() if n}
        if occupied and not replace:
            raise SystemExit(
                "the target already holds rows: "
                + ", ".join(f"{t}={n}" for t, n in sorted(occupied.items()))
                + ". Re-run with --replace to drop the schema first.")

        with conn.transaction():
            if replace:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE")
                             .format(sql.Identifier(schema)))
                conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
                conn.execute(sql.SQL("SET search_path TO {}")
                             .format(sql.Identifier(schema)))
                _create_tables(conn, backend)

            for suffix, _ddl, tables in SOURCES:
                path = base / suffix
                if not path.is_file():
                    continue
                source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                try:
                    names = {row[0] for row in source.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    for table in tables:
                        if table not in names:
                            continue
                        columns = _table_columns(source, table)
                        rows = list(_sqlite_rows(path, table, columns))
                        if not rows:
                            written[table] = 0
                            continue
                        _insert(conn, sql, schema, table, columns, rows)
                        written[table] = len(rows)
                finally:
                    source.close()

            _advance_sequences(conn, sql, schema, written)
    return written


def _create_tables(conn: Any, backend: Any) -> None:
    """Run each store module's own schema, one statement at a time.

    The DDL carries `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT
    EXISTS`, so re-running the migration against a schema that already exists is
    harmless.
    """
    for _suffix, ddl, _tables in SOURCES:
        for statement in backend.ddl(ddl).split(";"):
            if statement.strip():
                conn.execute(statement)


def _insert(conn: Any, sql: Any, schema: str, table: str,
            columns: list[str], rows: list[tuple]) -> None:
    """One multi-row INSERT per table.

    `OVERRIDING SYSTEM VALUE` is what lets an identity column take the source
    id; without it PostgreSQL rejects every explicit value. The boolean columns
    are declared `INTEGER` in the SQLite schema and `BOOLEAN` nowhere — the
    PostgreSQL DDL keeps them as integers too, so no per-column coercion is
    needed.
    """
    identity = IDENTITY_TABLES.get(table)
    one_row = sql.SQL("({})").format(
        sql.SQL(", ").join(sql.Placeholder() * len(columns)))
    statement = sql.SQL("INSERT INTO {} ({}){} VALUES {}").format(
        sql.Identifier(schema, table),
        sql.SQL(", ").join(sql.Identifier(c) for c in columns),
        sql.SQL(" OVERRIDING SYSTEM VALUE") if identity else sql.SQL(""),
        # One placeholder group per row: psycopg binds a flat parameter list to
        # the statement's placeholders in order, so a single group with all
        # rows appended is read as "15 placeholders but 1538 parameters".
        sql.SQL(", ").join([one_row] * len(rows)))
    conn.execute(statement, [value for row in rows for value in row])


def _advance_sequences(conn: Any, sql: Any, schema: str,
                       written: dict[str, int]) -> None:
    """Move each identity sequence past the highest id that was copied.

    Without this the first gateway insert reuses id 1 and fails on the primary
    key — the migration looks successful and the service breaks on its next
    audit row.
    """
    for table, column in IDENTITY_TABLES.items():
        if not written.get(table):
            continue
        conn.execute(sql.SQL(
            "SELECT setval(pg_get_serial_sequence({}, {}), "
            "COALESCE((SELECT MAX({}) FROM {}), 1), true)").format(
                sql.Literal(f'"{schema}"."{table}"'), sql.Literal(column),
                sql.Identifier(column), sql.Identifier(schema, table)))


def main(argv: list[str] | None = None, *, settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rag-store-migrate",
        description="Copy the gateway's SQLite state (audit, users, grants, "
                    "OAuth) into PostgreSQL. Reads the SQLite files; does not "
                    "modify them.")
    parser.add_argument("--url", required=True,
                        help="target libpq URL, e.g. "
                             "postgresql://user:pw@host:5432/ragstore")
    parser.add_argument("--schema", default=None,
                        help="target schema (default: RAG_STORE_DB_SCHEMA or ragstore)")
    parser.add_argument("--replace", action="store_true",
                        help="drop the target schema first; refuses to mix "
                             "with existing rows otherwise")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be copied and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    settings = settings or load_settings()
    schema = args.schema or settings.database_schema
    plan = read_plan(settings)

    print(f"source: {settings.audit_database.parent}")
    for path in plan.missing_files:
        print(f"  missing: {path}")
    for table, count in plan.tables.items():
        print(f"  {table:24} {count:>7}")
    print(f"  {'total':24} {plan.total:>7}")
    if args.dry_run:
        print(f"dry run: would write to {args.url} schema={schema}")
        return 0
    if plan.total == 0:
        print("nothing to migrate", file=sys.stderr)
        return 1

    written = migrate(settings, url=args.url, schema=schema, replace=args.replace)
    print(f"\nwritten to schema {schema}:")
    for table, count in written.items():
        print(f"  {table:24} {count:>7}")
    print(f"  {'total':24} {sum(written.values()):>7}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
