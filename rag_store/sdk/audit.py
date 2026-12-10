"""Append-only audit log for MCP tool calls.

One row per call, in its own SQLite file so audit retention policy never has to
touch the workbench ledger. Bodies are never recorded — only identifiers, sizes
and timings — so the audit trail can be shared without leaking documents.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_audit (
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
CREATE INDEX IF NOT EXISTS idx_mcp_audit_created ON mcp_audit(created_at);
CREATE INDEX IF NOT EXISTS idx_mcp_audit_tool ON mcp_audit(server, tool);
"""


class AuditLog:
    def __init__(self, database: Path):
        self.database = Path(database)
        self._ready = False

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.database, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            if not self._ready:
                conn.executescript(_SCHEMA)
                self._ready = True
            yield conn
            conn.commit()
        finally:
            conn.close()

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
                    "INSERT INTO mcp_audit(created_at,request_id,server,tool,client_id,"
                    "subject,scope,target,status,latency_ms,bytes_in,bytes_out,error,detail) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
        except sqlite3.Error as exc:
            # Audit must never break a tool call; fall back to the application log.
            logger.error("audit write failed tool=%s error=%s", tool, exc)

    def recent(self, limit: int = 100) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM mcp_audit ORDER BY id DESC LIMIT ?", (max(1, limit),))
            return [dict(row) for row in rows]
