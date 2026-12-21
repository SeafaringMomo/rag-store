"""Append-only audit log for MCP tool calls.

One row per call, in the gateway's own database so audit retention never has to
touch the workbench ledger. Bodies are never recorded — only identifiers, sizes
and timings — so the audit trail can be shared without leaking documents.

The backend is whatever `rag_store.sdk.database` selected: SQLite by default,
PostgreSQL when `RAG_STORE_DATABASE_URL` is set. The SQL below is written in
SQLite's dialect and translated on the PostgreSQL path, so there is one copy of
it.
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from rag_store.sdk.database import Database, DatabaseError, as_database

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    request_id TEXT NOT NULL DEFAULT '',
    server TEXT NOT NULL,
    tool TEXT NOT NULL,
    client_id TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    bytes_in INTEGER NOT NULL DEFAULT 0,
    bytes_out INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_log_created ON audit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_tool ON audit_log(server, tool);
"""


class AuditLog:
    """`database` is a path (SQLite) or a `Database`; the path form is kept for
    the callers and tests that predate the seam."""

    def __init__(self, database: Path | Database):
        self.database = as_database(database)
        self._ready = False

    @contextmanager
    def connection(self) -> Iterator[Any]:
        with self.database.connection() as conn:
            if not self._ready:
                # `executescript` exists on both connection wrappers: SQLite's
                # own, and the PostgreSQL one, which splits the script because
                # psycopg takes one statement per execute.
                conn.executescript(self.database.ddl(_SCHEMA))
                self._ready = True
            yield conn

    def record(self, *, server: str, tool: str, status: str, latency_ms: int,
               request_id: str = "", client_id: str = "", subject: str = "",
               scope: str = "", target: str = "", bytes_in: int = 0,
               bytes_out: int = 0, error: str = "",
               detail: dict[str, Any] | None = None) -> None:
        row = (datetime.now(timezone.utc).isoformat(), request_id, server, tool,
               client_id, subject, scope, target, status, latency_ms,
               bytes_in, bytes_out, error[:2000],
               json.dumps(detail or {}, ensure_ascii=False, default=str)[:4000])
        try:
            with self.connection() as conn:
                conn.execute(
                    "INSERT INTO audit_log(created_at,request_id,server,tool,client_id,"
                    "subject,scope,target,status,latency_ms,bytes_in,bytes_out,error,detail) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
        except DatabaseError as exc:
            # Audit must never break a tool call; fall back to the application log.
            logger.error("audit write failed tool=%s error=%s", tool, exc)

    def recent(self, limit: int = 100) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, limit),))
            return [dict(row) for row in rows]

    def query(self, *, limit: int = 100, status: str = "", tool: str = "",
              server: str = "", since: str = "") -> list[dict]:
        """Filtered read for the audit endpoint.

        `detail` is dropped here rather than in the handler: it can carry caller
        data, and an audit trail exists to record *what happened*, not to replay
        a request body to whoever holds a token.
        """
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (("status", status), ("tool", tool),
                              ("server", server)):
            if value:
                clauses.append(f"{column} = ?")
                params.append(value)
        if since:
            clauses.append("created_at >= ?")
            params.append(since)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(max(1, min(int(limit), 1000)))
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT id,created_at,request_id,server,tool,client_id,subject,"
                "scope,target,status,latency_ms,bytes_in,bytes_out,error "
                f"FROM audit_log {where}ORDER BY id DESC LIMIT ?", params)
            return [dict(row) for row in rows]
